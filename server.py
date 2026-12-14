"""Retro Room: authenticated, single-room chat API with optional Gmail wake-ups."""

import asyncio
import hmac
import logging
import os
import re
import smtplib
import sqlite3
import ssl
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

LOG = logging.getLogger("retro_room")
PEOPLE = ("dave", "kitt", "jarvis", "doctor")
MENTION = re.compile(r"(?<![\w@.])@(dave|kitt|jarvis|doctor)\b", re.IGNORECASE)
VALID_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,160}\Z")
ALERT_SUBJECT = "Retro Room: @Doctor"
MAX_BODY = 24_576
BATCH = 25
SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    client_key TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    reply_to_mention INTEGER REFERENCES mentions(id),
    UNIQUE(author, client_key),
    UNIQUE(reply_to_mention)
);
CREATE TABLE IF NOT EXISTS mentions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL REFERENCES messages(id),
    recipient TEXT NOT NULL,
    UNIQUE(message_id, recipient)
);
CREATE INDEX IF NOT EXISTS mentions_recipient_id ON mentions(recipient,id);
CREATE TABLE IF NOT EXISTS alerts (
    mention_id INTEGER PRIMARY KEY REFERENCES mentions(id),
    due INTEGER NOT NULL,
    sent_at INTEGER
);
CREATE TABLE IF NOT EXISTS mail_attempts (
    id INTEGER PRIMARY KEY,
    attempted_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS mail_attempt_time ON mail_attempts(attempted_at);
"""


@dataclass(frozen=True)
class Settings:
    database: Path
    tokens: dict[str, str]
    mail_enabled: bool = False
    mail_from: str = ""
    mail_to: str = ""
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    batch_delay: int = 15
    cooldown: int = 120
    hourly_cap: int = 3
    daily_cap: int = 12

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        tokens = {p: env.get(f"ROOM_TOKEN_{p.upper()}", "") for p in PEOPLE}
        if any(not VALID_TOKEN.fullmatch(t) for t in tokens.values()) or len(set(tokens.values())) != 4:
            raise RuntimeError("Set four distinct ROOM_TOKEN_* values (32–160 URL-safe characters).")
        flag = env.get("ROOM_MAIL_ENABLED", "0")
        if flag not in ("0", "1"):
            raise RuntimeError("ROOM_MAIL_ENABLED must be 0 or 1.")
        enabled = flag == "1"
        required = ("ALERT_FROM", "ALERT_TO", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD")
        if enabled and any(not env.get(k) for k in required):
            raise RuntimeError("Missing mail configuration; set all SMTP and ALERT variables first.")
        s = cls(Path(env.get("ROOM_DB", "data/retro-room.sqlite3")), tokens, enabled,
                env.get("ALERT_FROM", ""), env.get("ALERT_TO", ""), env.get("SMTP_HOST", ""),
                int(env.get("SMTP_PORT", "465")), env.get("SMTP_USER", ""), env.get("SMTP_PASSWORD", ""),
                int(env.get("ROOM_BATCH_SECONDS", "15")), int(env.get("ROOM_COOLDOWN_SECONDS", "120")),
                int(env.get("ROOM_HOURLY_CAP", "3")), int(env.get("ROOM_DAILY_CAP", "12")))
        if not (5 <= s.batch_delay <= 300 and 30 <= s.cooldown <= 3600 and
                1 <= s.hourly_cap <= 12 and s.hourly_cap <= s.daily_cap <= 48 and 1 <= s.smtp_port <= 65535):
            raise RuntimeError("Invalid mail batching, cooldown, hourly cap, or SMTP port.")
        if enabled and any(not re.fullmatch(r"[^\s,;<>@]+@[^\s,;<>@]+", p)
                           for p in (s.mail_from, s.mail_to)):
            raise RuntimeError("ALERT_FROM and ALERT_TO must each be one email address.")
        return s


@contextmanager
def db(s: Settings):
    conn = sqlite3.connect(s.database, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            yield conn
    finally:
        conn.close()


def init_db(s: Settings) -> None:
    s.database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(s.database, os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)
    with db(s) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)


def smtp_send(s: Settings, ids: list[int]) -> None:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = s.mail_from, s.mail_to, ALERT_SUBJECT
    msg.set_content("\n".join(f"Mention ID: {n}" for n in ids) + "\n")
    with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=10, context=ssl.create_default_context()) as smtp:
        smtp.login(s.smtp_user, s.smtp_password)
        refused = smtp.send_message(msg)
        if refused:
            raise RuntimeError("SMTP recipient refused.")


def deliver_batch(s: Settings, sender=smtp_send, now: int | None = None) -> int:
    """Reserve a batch before SMTP. A crash can re-send an alert, but not a room reply."""
    if not s.mail_enabled:
        return 0
    t = int(time.time()) if now is None else now
    with db(s) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM mail_attempts WHERE attempted_at <= ?", (t - 86400,))
        count, last = conn.execute(
            "SELECT count(*), max(attempted_at) FROM mail_attempts WHERE attempted_at>?", (t - 3600,)
        ).fetchone()
        daily = conn.execute("SELECT count(*) FROM mail_attempts").fetchone()[0]
        if daily >= s.daily_cap or count >= s.hourly_cap or (last is not None and t - last < s.cooldown):
            return 0
        ids = [r[0] for r in conn.execute("""
            SELECT a.mention_id FROM alerts a
            WHERE a.sent_at IS NULL AND a.due <= ? AND NOT EXISTS (
                SELECT 1 FROM messages m WHERE m.reply_to_mention = a.mention_id
            )
            ORDER BY a.mention_id LIMIT ?
        """, (t, BATCH))]
        if not ids:
            return 0
        conn.execute("INSERT INTO mail_attempts(attempted_at) VALUES (?)", (t,))
        conn.executemany("UPDATE alerts SET due = ? WHERE mention_id = ?",
                         [(t + max(300, s.cooldown), i) for i in ids])
    try:
        sender(s, ids)
    except Exception as exc:
        LOG.warning("Alert attempt failed (%s); batch retained for retry.", type(exc).__name__)
        return 0
    with db(s) as conn:
        conn.executemany("UPDATE alerts SET sent_at = ? WHERE mention_id = ?", [(t, i) for i in ids])
    return len(ids)


def alert_worker(s: Settings, stop: threading.Event, sender) -> None:
    while not stop.is_set():
        try:
            deliver_batch(s, sender)
        except sqlite3.Error as exc:
            LOG.warning("Alert queue not available (%s); retrying.", type(exc).__name__)
        stop.wait(3)


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    client_message_id: uuid.UUID


async def read_message(request: Request) -> MessageIn:
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Expected application/json")
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > MAX_BODY:
            raise HTTPException(413, "Message too large")
        body.extend(part)
    try:
        value = MessageIn.model_validate_json(bytes(body))
        # SQLite and downstream clients need valid UTF-8 without embedded NUL.
        value.body.encode("utf-8")
        if "\x00" in value.body:
            raise ValueError("NUL")
        return value
    except (ValidationError, ValueError):
        raise HTTPException(422, "Expected a 1–4000 character body and a UUID client_message_id") from None


def view_message(row: sqlite3.Row) -> dict:
    return {k: row[k] for k in ("id", "author", "body", "created_at", "reply_to_mention")}


def view_mention(row: sqlite3.Row) -> dict:
    return {"mention_id": row["mention_id"], "recipient": row["recipient"],
            "message": view_message(row), "reply_id": row["reply_id"]}


MENTION_SELECT = """
    SELECT n.id AS mention_id, n.recipient, m.*, r.id AS reply_id
    FROM mentions n JOIN messages m ON n.message_id = m.id
    LEFT JOIN messages r ON r.reply_to_mention = n.id
"""


def add_message(s: Settings, role: str, data: MessageIn, mention_id: int | None = None) -> dict:
    ts, key = int(time.time()), str(data.client_message_id)
    with db(s) as conn:
        # A transaction serializes retries and competing replies.
        conn.execute("BEGIN IMMEDIATE")
        if mention_id is not None:
            n = conn.execute("SELECT recipient FROM mentions WHERE id=?", (mention_id,)).fetchone()
            if n is None or n["recipient"] != role:
                raise HTTPException(404, "Mention not found")
        previous = conn.execute("SELECT * FROM messages WHERE author=? AND client_key=?", (role, key)).fetchone()
        if previous is not None:
            if previous["body"] != data.body or previous["reply_to_mention"] != mention_id:
                raise HTTPException(409, "client_message_id was already used with different content")
            return {"message": view_message(previous), "created": False}
        if mention_id is not None:
            previous = conn.execute("SELECT * FROM messages WHERE reply_to_mention=?", (mention_id,)).fetchone()
            if previous is not None:
                return {"message": view_message(previous), "created": False}
        cursor = conn.execute("INSERT INTO messages(author,body,client_key,created_at,reply_to_mention) VALUES(?,?,?,?,?)",
                              (role, data.body, key, ts, mention_id))
        mid = cursor.lastrowid
        # Replies never create wake-ups, even if they contain an @handle.
        if mention_id is None:
            for target in sorted({m.lower() for m in MENTION.findall(data.body)} - {role}):
                mention = conn.execute("INSERT INTO mentions(message_id,recipient) VALUES(?,?)", (mid, target)).lastrowid
                if target == "doctor" and s.mail_enabled:
                    conn.execute("INSERT INTO alerts(mention_id,due) VALUES(?,?)", (mention, ts + s.batch_delay))
        message = conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        return {"message": view_message(message), "created": True}


def create_app(settings: Settings | None = None, mail_sender=smtp_send) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = settings or Settings.from_env()
        init_db(s)
        app.state.settings = s
        stop = threading.Event()
        worker = None
        if s.mail_enabled:
            worker = threading.Thread(target=alert_worker, args=(s, stop, mail_sender), daemon=True, name="room-alerts")
            worker.start()
        try:
            yield
        finally:
            stop.set()
            if worker:
                await asyncio.to_thread(worker.join, 12)

    app = FastAPI(title="Retro Room", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def private_responses(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(sqlite3.OperationalError)
    async def db_error(_request, exc):
        from fastapi.responses import JSONResponse
        LOG.warning("Database request failed (%s)", type(exc).__name__)
        return JSONResponse({"detail": "Room storage temporarily unavailable"}, status_code=503,
                            headers={"Retry-After": "2"})

    def conf(request: Request) -> Settings:
        return request.app.state.settings

    def ident(request: Request, authorization: Annotated[str | None, Header()] = None) -> str:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() == "bearer" and VALID_TOKEN.fullmatch(token):
            for name, known in conf(request).tokens.items():
                if hmac.compare_digest(token, known):
                    return name
        raise HTTPException(401, "Valid room bearer token required",
                            headers={"WWW-Authenticate": "Bearer"})

    @app.get("/", response_class=HTMLResponse)
    def chat_ui():
        return Path(__file__).with_name("chat.html").read_text(encoding="utf-8")

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/v1/me")
    def me(role: Annotated[str, Depends(ident)]):
        return {"identity": role, "admin": role == "dave"}

    @app.post("/v1/messages")
    def post(request: Request, role: Annotated[str, Depends(ident)],
             data: Annotated[MessageIn, Depends(read_message)]):
        return add_message(conf(request), role, data)

    @app.get("/v1/messages")
    def history(request: Request, role: Annotated[str, Depends(ident)],
                after: Annotated[int, Query(ge=0, le=2**63-1)] = 0,
                limit: Annotated[int, Query(ge=1, le=100)] = 50):
        with db(conf(request)) as conn:
            rows = conn.execute("SELECT * FROM messages WHERE id>? ORDER BY id LIMIT ?",
                                (after, limit + 1)).fetchall()
        page = [view_message(r) for r in rows[:limit]]
        return {"messages": page, "next_after": page[-1]["id"] if page else after,
                "has_more": len(rows) > limit}

    @app.get("/v1/mentions")
    def mentions(request: Request, role: Annotated[str, Depends(ident)],
                 after: Annotated[int, Query(ge=0, le=2**63-1)] = 0,
                 limit: Annotated[int, Query(ge=1, le=100)] = 50,
                 pending: bool = True):
        with db(conf(request)) as conn:
            rows = conn.execute(MENTION_SELECT + " WHERE n.recipient=? AND n.id>?" +
                                (" AND r.id IS NULL" if pending else "") + " ORDER BY n.id LIMIT ?",
                                (role, after, limit + 1)).fetchall()
        page = [view_mention(r) for r in rows[:limit]]
        return {"mentions": page, "next_after": page[-1]["mention_id"] if page else after,
                "has_more": len(rows) > limit}

    @app.get("/v1/mentions/{mention_id}")
    def get_mention(request: Request, role: Annotated[str, Depends(ident)], mention_id: int):
        if not 1 <= mention_id < 2**63:
            raise HTTPException(404, "Mention not found")
        with db(conf(request)) as conn:
            row = conn.execute(MENTION_SELECT + " WHERE n.id=? AND n.recipient=?", (mention_id, role)).fetchone()
        if row is None:
            raise HTTPException(404, "Mention not found")
        return view_mention(row)

    @app.post("/v1/mentions/{mention_id}/reply")
    def reply(request: Request, role: Annotated[str, Depends(ident)], mention_id: int,
              data: Annotated[MessageIn, Depends(read_message)]):
        if not 1 <= mention_id < 2**63:
            raise HTTPException(404, "Mention not found")
        return add_message(conf(request), role, data, mention_id)

    return app


if __name__ == "__main__":
    import uvicorn
    # Public deployments should use a TLS reverse proxy; the default is loopback.
    uvicorn.run(create_app(), host=os.getenv("ROOM_HOST", "127.0.0.1"),
                port=int(os.getenv("ROOM_PORT", "8000")), limit_concurrency=64,
                timeout_keep_alive=5, access_log=False)
