"""Run the actual Python server over loopback and drive it with stdlib HTTP."""
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as tmp:
        tokens = {x: secrets.token_urlsafe(32) for x in ("DAVE", "KITT", "JARVIS", "DOCTOR")}
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = {**os.environ, **{f"ROOM_TOKEN_{x}": token for x, token in tokens.items()},
               "ROOM_DB": str(Path(tmp) / "smoke.sqlite3"), "ROOM_MAIL_ENABLED": "0",
               "ROOM_HOST": "127.0.0.1", "ROOM_PORT": str(port)}
        cmd = [sys.executable, str(root / "server.py")]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def req(path, role=None, text=None, client_id=None):
            headers = {"Authorization": f"Bearer {tokens[role]}"} if role else {}
            data = None
            if text is not None:
                data = json.dumps({"body": text, "client_message_id": client_id or str(uuid.uuid4())}).encode()
                headers["Content-Type"] = "application/json"
            with opener.open(urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                                    data=data, headers=headers), timeout=2) as response:
                return json.load(response)

        def run(check):
            with subprocess.Popen(cmd, env=env, cwd=root) as proc:
                try:
                    deadline = time.monotonic() + 10
                    while True:
                        if proc.poll() is not None:
                            raise RuntimeError(f"server exited ({proc.returncode})")
                        try:
                            req("/healthz")
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(0.05)
                    return check()
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()

        def first_run():
            try:
                req("/v1/messages")
            except urllib.error.HTTPError as error:
                assert error.code == 401
            else:
                raise AssertionError("Anonymous chat history was readable")
            sent = req("/v1/messages", "DAVE", "@KITT @JARVIS @Doctor check in")
            for who in ("KITT", "JARVIS", "DOCTOR"):
                [mention] = req("/v1/mentions", who)["mentions"]
                n = mention["mention_id"]
                assert req(f"/v1/mentions/{n}", who)["message"]["id"] == sent["message"]["id"]
                first = req(f"/v1/mentions/{n}/reply", who, f"Received by {who}")
                second = req(f"/v1/mentions/{n}/reply", who, f"Retry by {who}")
                assert first["created"] and not second["created"]
                assert first["message"]["id"] == second["message"]["id"]
                assert req("/v1/mentions", who)["mentions"] == []
            return req("/v1/messages", "DAVE")["messages"]

        original = run(first_run)
        assert len(original) == 4
        recovered = run(lambda: req("/v1/messages", "DAVE")["messages"])
        assert recovered == original
        print("PASS: live Python server, all three identities, retry-safe replies, and persistence after restart")


if __name__ == "__main__":
    main()
