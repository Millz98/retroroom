"""Local test suite. No mail is sent to an external address."""
import concurrent.futures
import os
import tempfile
import threading
import time
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import server


def body(text, key=None):
    return {"body": text, "client_message_id": key or str(uuid.uuid4())}


class RoomTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tokens = {p: uuid.uuid4().hex for p in server.PEOPLE}
        self.s = server.Settings(Path(self.tmp.name) / "room.sqlite3", self.tokens)

    def headers(self, role):
        return {"Authorization": f"Bearer {self.tokens[role]}"}

    def direct(self, s, author, content):
        return server.add_message(s, author, server.MessageIn(**body(content)))

    def test_auth_and_history(self):
        with TestClient(server.create_app(self.s)) as c:
            self.assertEqual(c.get("/healthz").status_code, 200)
            self.assertEqual(c.get("/v1/messages").status_code, 401)
            self.assertEqual(c.get("/v1/me", headers=self.headers("dave")).json()["admin"], True)
            self.assertEqual(c.get("/v1/me", headers=self.headers("doctor")).json()["identity"], "doctor")
            h = self.headers("dave")
            data = body("Hello @KITT @Doctor @doctor")
            first = c.post("/v1/messages", headers=h, json=data).json()
            self.assertTrue(first["created"])
            self.assertEqual(first["message"]["author"], "dave")
            again = c.post("/v1/messages", headers=h, json=data).json()
            self.assertFalse(again["created"])
            self.assertEqual(again["message"]["id"], first["message"]["id"])
            self.assertEqual(c.post("/v1/messages", headers=h, json={**data, "body":"other"}).status_code, 409)
            self.assertEqual(c.post("/v1/messages", headers=h, json={**body("hi"), "author":"doctor"}).status_code, 422)
            self.assertEqual(c.post("/v1/messages", headers=h, json=body("x"*30000)).status_code, 413)
            self.assertEqual(c.get("/v1/messages", headers=h, params={"after":first["message"]["id"]}).json()["messages"], [])
            self.assertEqual(c.get("/v1/messages", headers=h).headers["cache-control"], "no-store")
            with server.db(self.s) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM alerts").fetchone()[0], 0)

    def test_mentions_private_and_concurrent_replies(self):
        with TestClient(server.create_app(self.s)) as c:
            for t in ["@Doctor @doctor @KITT", "@JARVIS"]:
                self.assertEqual(c.post("/v1/messages", headers=self.headers("dave"), json=body(t)).status_code, 200)
            doctor = self.headers("doctor")
            rows = c.get("/v1/mentions", headers=doctor).json()["mentions"]
            self.assertEqual(len(rows), 1)
            mid = rows[0]["mention_id"]
            path = f"/v1/mentions/{mid}"
            self.assertEqual(c.get(path, headers=self.headers("jarvis")).status_code, 404)
            self.assertEqual(c.post(path+"/reply", headers=self.headers("jarvis"), json=body("not mine")).status_code, 404)
            self.assertEqual(c.get(path, headers=doctor).json()["message"]["author"], "dave")
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as e:
                replies = list(e.map(lambda n: c.post(path+"/reply", headers=doctor,
                                      json=body(f"reply {n}, @KITT")).json(), range(8)))
            self.assertEqual(sum(x["created"] for x in replies), 1)
            self.assertEqual(len({x["message"]["id"] for x in replies}), 1)
            self.assertEqual(c.get("/v1/mentions", headers=doctor).json()["mentions"], [])
            self.assertEqual(len(c.get("/v1/mentions", headers=self.headers("kitt")).json()["mentions"]), 1)
            self.assertEqual(c.get(path, headers=doctor).json()["reply_id"], replies[0]["message"]["id"])
        with TestClient(server.create_app(self.s)) as c:
            self.assertEqual(len(c.get("/v1/messages", headers=doctor).json()["messages"]), 3)

    def test_cursor(self):
        with TestClient(server.create_app(self.s)) as c:
            h = self.headers("kitt")
            for n in range(3):
                c.post("/v1/messages", headers=h, json=body(str(n)))
            x = c.get("/v1/messages?limit=2", headers=h).json()
            self.assertTrue(x["has_more"])
            y = c.get(f"/v1/messages?limit=2&after={x['next_after']}", headers=h).json()
            self.assertEqual([m["body"] for m in y["messages"]], ["2"])
            self.assertFalse(y["has_more"])

    def test_batch_cooldown_and_cap(self):
        s = replace(self.s, mail_enabled=True, batch_delay=15, cooldown=120, hourly_cap=2, daily_cap=2)
        server.init_db(s)
        t = int(time.time())
        sent = []
        for _ in range(3):
            self.direct(s, "kitt", "@Doctor")
        capture = lambda _, ids: sent.append(ids)
        self.assertEqual(server.deliver_batch(s, capture, t+10), 0)
        self.assertEqual(server.deliver_batch(s, capture, t+20), 3)
        self.direct(s, "dave", "@Doctor")
        self.assertEqual(server.deliver_batch(s, capture, t+60), 0)
        self.assertEqual(server.deliver_batch(s, capture, t+150), 1)
        self.direct(s, "jarvis", "@Doctor")
        self.assertEqual(server.deliver_batch(s, capture, t+400), 0)
        self.assertEqual(server.deliver_batch(s, capture, t+4000), 0)
        self.assertEqual(server.deliver_batch(s, capture, t+87000), 1)
        self.assertEqual(list(map(len, sent)), [3, 1, 1])

    def test_message_triggers_background_alert_without_external_mail(self):
        s = replace(self.s, mail_enabled=True, batch_delay=0)
        seen, event = [], threading.Event()
        def fake_sender(_, ids):
            seen.extend(ids)
            event.set()
        with TestClient(server.create_app(s, mail_sender=fake_sender)) as c:
            self.assertEqual(c.post("/v1/messages", headers=self.headers("kitt"),
                                    json=body("Please check this, @Doctor")).status_code, 200)
            self.assertTrue(event.wait(6), "Worker did not deliver the alert")
            [mention] = c.get("/v1/mentions", headers=self.headers("doctor")).json()["mentions"]
            self.assertEqual(seen, [mention["mention_id"]])

    def test_failure_retries_without_losing_mention(self):
        s = replace(self.s, mail_enabled=True)
        server.init_db(s)
        self.direct(s, "dave", "@Doctor")
        t = int(time.time()) + 30
        def fail(*args):
            raise TimeoutError()
        self.assertEqual(server.deliver_batch(s, fail, t), 0)
        capture = []
        cb = lambda _, ids: capture.extend(ids)
        self.assertEqual(server.deliver_batch(s, cb, t+299), 0)
        self.assertEqual(server.deliver_batch(s, cb, t+301), 1)
        self.assertEqual(server.deliver_batch(s, cb, t+1000), 0)
        self.assertEqual(len(capture), 1)

    def test_mail_has_only_ids_and_correct_sender(self):
        s = replace(self.s, mail_from="sender@example.test", mail_to="recipient@example.test",
                    smtp_host="smtp.example.test", smtp_user="sender@example.test", smtp_password="test-not-a-secret")
        with patch("server.smtplib.SMTP_SSL") as smtp:
            conn = smtp.return_value.__enter__.return_value
            conn.send_message.return_value = {}
            server.smtp_send(s, [6, 19])
            msg = conn.send_message.call_args.args[0]
            self.assertEqual(msg["Subject"], server.ALERT_SUBJECT)
            self.assertEqual(msg["To"], "recipient@example.test")
            self.assertEqual(msg.get_content(), "Mention ID: 6\nMention ID: 19\n")
            conn.login.assert_called_once_with(s.smtp_user, s.smtp_password)

    def test_quiet_when_answered_before_alert(self):
        s = replace(self.s, mail_enabled=True)
        server.init_db(s)
        self.direct(s, "dave", "@Doctor")
        with server.db(s) as conn:
            mention = conn.execute("SELECT id FROM mentions").fetchone()[0]
        server.add_message(s, "doctor", server.MessageIn(**body("Done")), mention)
        self.assertEqual(server.deliver_batch(s, lambda *_: self.fail("Unexpected alert"),
                                              int(time.time())+50), 0)

    def test_env_rejects_missing_and_duplicate_keys(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(RuntimeError):
            server.Settings.from_env()
        with patch.dict(os.environ, {f"ROOM_TOKEN_{k.upper()}": "a"*32 for k in server.PEOPLE},
                        clear=True), self.assertRaises(RuntimeError):
            server.Settings.from_env()


if __name__ == "__main__":
    unittest.main()
