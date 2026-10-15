"""Private durable inbox/outbox. SQLite transactions coordinate all host processes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .html_render import render_chunks


MEDIA_RE = re.compile(r'MEDIA:(\S+)')
VOICE_EXTS = {'.ogg', '.oga', '.opus', '.mp3', '.m4a', '.wav'}


def split_media(text: str):
    """Pull Hermes ``MEDIA:<path>`` tags (and the ``[[audio_as_voice]]`` hint) out of a reply.
    Returns (clean text, [(path, as_voice)]); audio files go out as Telegram voice notes."""
    if 'MEDIA:' not in (text or ''):
        return text, []
    found = []
    for match in MEDIA_RE.finditer(text):
        path = match.group(1).rstrip('.,;)]>\'"`')
        if path and path not in [p for p, _ in found]:
            found.append((path, Path(path).suffix.lower() in VOICE_EXTS))
    clean = MEDIA_RE.sub('', text).replace('[[audio_as_voice]]', '')
    clean = re.sub(r'[ \t]+\n', '\n', clean)
    clean = re.sub(r'\n{3,}', '\n\n', clean).strip()
    return clean, found


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        self.path = self.root / "mirror.sqlite3"
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        # WAL: readers (status checks, other hook processes, sqlite3 inspection) no longer block
        # the poller's writes, which previously surfaced as "Polling failed" lock errors.
        try:
            conn = sqlite3.connect(self.path, timeout=10)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.close()
        except sqlite3.Error:
            pass
        with self.tx() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS inbox (
                    id TEXT PRIMARY KEY, update_id INTEGER UNIQUE NOT NULL,
                    text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    route TEXT, error TEXT, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS outbox (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
                    body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    message_id INTEGER, error TEXT, ready REAL NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0);
            """)
            columns = {r[1] for r in db.execute('PRAGMA table_info(outbox)')}
            for name, declaration in {'html': 'TEXT', 'kind': "TEXT NOT NULL DEFAULT 'final'",
                                      'revision': 'INTEGER NOT NULL DEFAULT 0',
                                      'created': 'REAL NOT NULL DEFAULT 0'}.items():
                if name not in columns:
                    db.execute(f'ALTER TABLE outbox ADD COLUMN {name} {declaration}')
            inbox_columns = {r[1] for r in db.execute('PRAGMA table_info(inbox)')}
            for name, declaration in {'tg_message_id': 'INTEGER', 'reaction_sent': 'TEXT',
                                      'attempt': 'INTEGER NOT NULL DEFAULT 0',
                                      'retry_at': 'REAL NOT NULL DEFAULT 0'}.items():
                if name not in inbox_columns:
                    db.execute(f'ALTER TABLE inbox ADD COLUMN {name} {declaration}')
            db.executescript("""
                CREATE TABLE IF NOT EXISTS live_turns (
                    id TEXT PRIMARY KEY, session_id TEXT, origin TEXT, active INTEGER,
                    expires REAL, typing_next REAL, last_interim TEXT, interim_key TEXT);
                CREATE TABLE IF NOT EXISTS live_tools (
                    id TEXT PRIMARY KEY, turn_id TEXT, batch TEXT, line TEXT, started REAL,
                    status TEXT, duration REAL);
                CREATE TABLE IF NOT EXISTS api_events (
                    id INTEGER PRIMARY KEY, at REAL, kind TEXT, item TEXT, message_id INTEGER,
                    outcome TEXT);
            """)

    @contextmanager
    def tx(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def get(self, key: str, default=None):
        with self.tx() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    @staticmethod
    def put(db, key, value):
        db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(value)))

    def set(self, key, value):
        with self.tx() as db:
            self.put(db, key, value)

    @staticmethod
    def enqueue(db, key: str, text: str, kind='final', ready=0):
        text, attachments = split_media(text)
        for index, (path, voice) in enumerate(attachments):
            db.execute("INSERT OR IGNORE INTO outbox(id,body,html,kind,created,ready) VALUES (?,?,?,?,?,?)",
                       (f"{key}:media{index}", path, None, 'voice' if voice else 'document', time.time(), ready))
        for index, chunk in enumerate(render_chunks(text)):
            if not chunk['plain'].strip():
                continue
            db.execute("INSERT OR IGNORE INTO outbox(id,body,html,kind,created,ready) VALUES (?,?,?,?,?,?)",
                       (f"{key}:{index}", chunk['plain'], chunk['html'], kind, time.time(), ready))

    def enqueue_text(self, key: str, text: str):
        with self.tx() as db:
            self.enqueue(db, key, text)

    def offset(self) -> int:
        return self.get("offset", 0)

    def accept(self, update_id: int, text: str | None, local_reply: str | None = None,
               message_id: int | None = None) -> str:
        """Durable admission + offset in one commit. Repeated updates are harmless."""
        identity = hashlib.sha256(f"telegram-update:{update_id}".encode()).hexdigest()
        with self.tx() as db:
            prior = db.execute('SELECT id FROM inbox WHERE update_id=?', (update_id,)).fetchone()
            if prior:
                identity = prior['id']
            else:
                salt = 0
                while db.execute('SELECT 1 FROM inbox WHERE substr(id,1,6)=?', (identity[:6],)).fetchone():
                    salt += 1
                    identity = hashlib.sha256(f'telegram-update:{update_id}:{salt}'.encode()).hexdigest()
            if text is not None:
                db.execute("INSERT OR IGNORE INTO inbox(id,update_id,text,status,created,tg_message_id) "
                           "VALUES (?,?,?,?,?,?)",
                           (identity, update_id, text, "local" if local_reply else "pending", time.time(),
                            message_id if isinstance(message_id, int) else None))
                if local_reply:
                    self.enqueue(db, f"local:{identity}", local_reply)
            # Synthetic tests use negative ids and never advance the real cursor.
            if update_id >= 0:
                row = db.execute("SELECT value FROM meta WHERE key='offset'").fetchone()
                self.put(db, "offset", max(json.loads(row[0]) if row else 0, update_id + 1))
        return identity

    def recover(self):
        """Crash windows are unknown, never authorization for duplicate side effects.

        A CLI turn that was mid-flight when the worker died was killed with it (launchd tears
        down the job's process group), so it is not still running: fail it visibly, never
        replay it, and do not hold every later message behind it. Mailbox turns stay in
        'waiting' so their durable receipt (or owner loss) decides the outcome.
        Returns the ids of interrupted CLI turns so the caller can tell the owner."""
        with self.tx() as db:
            db.execute("UPDATE outbox SET status='uncertain',error='sender interrupted; inspect before retry' WHERE status='sending'")
            db.execute("UPDATE inbox SET status='waiting' WHERE status='delivering' AND route='mailbox'")
            ids = [r['id'] for r in db.execute(
                "SELECT id FROM inbox WHERE status='delivering' AND COALESCE(route,'cli')='cli'")]
            db.execute("UPDATE inbox SET status='failed',error='interrupted by mirror restart; not replayed' "
                       "WHERE status='delivering' AND COALESCE(route,'cli')='cli'")
        return ids

    def claim_input(self):
        with self.tx() as db:
            # One unresolved input blocks following turns to preserve serialization.
            if db.execute("SELECT 1 FROM inbox WHERE status IN ('delivering','uncertain','waiting') LIMIT 1").fetchone():
                return None
            row = db.execute("SELECT * FROM inbox WHERE status='pending' ORDER BY created,update_id LIMIT 1").fetchone()
            # A resuming turn keeps its place in line: later messages may depend on it.
            if row and row['retry_at'] <= time.time():
                db.execute("UPDATE inbox SET status='delivering' WHERE id=?", (row['id'],))
                return dict(row)
        return None

    RESUME_NOTE = ("\n\n[Telegram mirror: an earlier attempt at this request was interrupted before it "
                   "finished. Check this conversation for what was already done (emails, messages, "
                   "files) and continue from there. Do not repeat actions that already completed.]")

    def schedule_resume(self, identity, why, delay):
        """Put an interrupted turn back in line with a resume note. Same session, so the agent
        sees its own earlier tool calls and can skip side effects that already happened."""
        with self.tx() as db:
            db.execute("UPDATE inbox SET status='pending',attempt=attempt+1,retry_at=?,error=?,"
                       "text=CASE WHEN instr(text,?)>0 THEN text ELSE text||? END WHERE id=?",
                       (time.time() + delay, f'resuming: {why}', self.RESUME_NOTE, self.RESUME_NOTE,
                        identity))

    def attempt_of(self, identity):
        with self.tx() as db:
            row = db.execute("SELECT attempt FROM inbox WHERE id=?", (identity,)).fetchone()
        return row['attempt'] if row else 0

    # Receipt reactions on the user's own Telegram message, derived from inbox status so every
    # status transition (including crash recovery) is reflected without per-path bookkeeping.
    RECEIPT_SQL = ("CASE WHEN status='pending' THEN :seen "
                   "WHEN status IN ('delivering','waiting','settled') THEN :delivered "
                   "WHEN status IN ('uncertain','failed') THEN :problem END")

    def claim_reaction(self, emojis: dict, horizon: float = 172800):
        """Oldest message whose visible receipt differs from its status (48h window)."""
        with self.tx() as db:
            row = db.execute(
                f"SELECT id, tg_message_id, {self.RECEIPT_SQL} AS want FROM inbox "
                "WHERE tg_message_id IS NOT NULL AND created > :since "
                f"AND COALESCE(reaction_sent,'') != COALESCE({self.RECEIPT_SQL},'') "
                "ORDER BY created LIMIT 1",
                {**emojis, 'since': time.time() - horizon}).fetchone()
            return dict(row) if row and row['want'] else None

    def mark_reaction(self, identity, emoji):
        with self.tx() as db:
            db.execute("UPDATE inbox SET reaction_sent=? WHERE id=?", (emoji, identity))

    def finish_input(self, identity, status, route=None, error=None):
        with self.tx() as db:
            db.execute("UPDATE inbox SET status=?,route=COALESCE(?,route),error=? WHERE id=?",
                       (status, route, error, identity))

    def release_held(self) -> int:
        """Owner-acknowledged: held turns become 'failed' so the queue moves again.
        Nothing is replayed; the owner resends what still matters."""
        with self.tx() as db:
            return db.execute("UPDATE inbox SET status='failed' WHERE status IN ('uncertain','delivering','waiting')").rowcount

    def claim_output(self):
        with self.tx() as db:
            row = db.execute("SELECT * FROM outbox WHERE status IN ('pending','sending') ORDER BY seq LIMIT 1").fetchone()
            if not row or row['status'] == 'sending' or row['ready'] > time.time():
                return None
            db.execute("UPDATE outbox SET status='sending',attempts=attempts+1 WHERE seq=?", (row['seq'],))
            return dict(row)

    def finish_output(self, seq, status, message_id=None, error=None, delay=0, revision=None):
        with self.tx() as db:
            current = db.execute('SELECT revision FROM outbox WHERE seq=?', (seq,)).fetchone()
            if status == 'sent' and revision is not None and current['revision'] != revision:
                status = 'pending'  # A tool completed while its send/edit was in flight.
            db.execute("UPDATE outbox SET status=?,message_id=?,error=?,ready=? WHERE seq=?",
                       (status, message_id, error, time.time() + delay, seq))

    def inbound_for_text(self, db, text):
        # Only a marker issued by this profile counts, not arbitrary 'via Telegram' prose.
        import re
        match = re.search(r"📱 via Telegram \[([0-9a-f]{64})\]:\n", text)
        if match:
            row = db.execute("SELECT * FROM inbox WHERE id=?", (match[1],)).fetchone()
            if row and f"📱 via Telegram [{row['id']}]:\n{row['text']}" in text:
                return dict(row)
        match = re.match(r'📱 \[([0-9a-f]{6})\] ', text)
        if match:
            rows = db.execute('SELECT * FROM inbox WHERE substr(id,1,6)=?', (match[1],)).fetchall()
            exact = [r for r in rows if marker(dict(r)) == text]
            if len(exact) == 1:
                return dict(exact[0])
        return None

    def record_turn(self, turn_id, user_text, reply, user_label, bot_label, skip_reply=False):
        with self.tx() as db:
            inbound = self.inbound_for_text(db, user_text)
            key = f"inbound:{inbound['id']}" if inbound else f"turn:{turn_id}"
            if not db.execute("INSERT OR IGNORE INTO turns VALUES (?)", (key,)).rowcount:
                return False
            if not inbound and user_text:
                self.enqueue(db, f"{key}:user", f"👤 {user_label} (Desktop): {user_text}")
            if reply and not skip_reply:
                self.enqueue(db, f"{key}:reply", f"🤖 {bot_label}: {reply}")
            if inbound:
                db.execute("UPDATE inbox SET status='settled',error=NULL WHERE id=?", (inbound['id'],))
            return True

    def reply_once(self, identity, reply, bot_label):
        with self.tx() as db:
            key = f"inbound:{identity}"
            # If the hook already owns the turn, stdout/receipt is never a second reply.
            if db.execute("INSERT OR IGNORE INTO turns VALUES (?)", (key,)).rowcount and reply:
                self.enqueue(db, f"{key}:reply", f"🤖 {bot_label}: {reply}")
            db.execute("UPDATE inbox SET status='settled',error=NULL WHERE id=?", (identity,))

    def summary(self):
        with self.tx() as db:
            return {table: dict(db.execute(f"SELECT status,count(*) FROM {table} GROUP BY status").fetchall())
                    for table in ('inbox', 'outbox')}


def marker(row: dict) -> str:
    return f"📱 [{row['id'][:6]}] {row['text']}"


def delivery_key(identity: str, attempt: int = 0) -> str:
    """Mailbox tickets are immutable per id, so each resume attempt needs its own key."""
    if not attempt:
        return identity
    return hashlib.sha256(f'{identity}:resume:{attempt}'.encode()).hexdigest()
