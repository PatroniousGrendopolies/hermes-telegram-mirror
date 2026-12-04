"""Isolated Hermes compatibility boundary (core is never modified).

PluginContext.inject_message is process-local: a messaging gateway cannot target a
separate Desktop process through it. In particular, a True gateway return can
precede asynchronous 'unknown route' rejection. Do NOT probe that path then fall
back: that could run two turns. This adapter uses Hermes' existing owner-pinned
Bot Chat mailbox when open, and its public CLI when unowned. No private DM tool
or agent impersonation is used.
"""
from __future__ import annotations

import fcntl
import os
import shutil
import sqlite3
import subprocess
import uuid
from pathlib import Path


class DeliveryError(Exception):
    pass


_CHAIN_STEP_SQL = """
    SELECT child.id FROM sessions parent
    JOIN sessions child ON child.parent_session_id = parent.id
    WHERE parent.id = ? AND parent.end_reason = 'compression'
      AND json_extract(COALESCE(child.model_config, '{}'), '$._branched_from') IS NULL
      AND json_extract(COALESCE(child.model_config, '{}'), '$._delegate_from') IS NULL
      AND COALESCE(child.source, '') != 'tool'
    ORDER BY CASE WHEN child.end_reason = 'compression' THEN 0
                  WHEN child.ended_at IS NULL THEN 1 ELSE 2 END,
             child.started_at DESC
    LIMIT 1
"""


def resolve_session(home: Path, override: str | None = None) -> str:
    with sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True) as db:
        if override:
            rows = db.execute("SELECT id FROM sessions WHERE id=?", (override,)).fetchall()
        else:
            rows = db.execute("SELECT id FROM sessions WHERE title='Bot Chat' AND hidden=1 AND archived=0").fetchall()
    if len(rows) != 1:
        raise DeliveryError("Expected exactly one unarchived hidden Bot Chat; set session_id explicitly")
    # Hermes 0.23.3 removed SessionDB.get_compression_tip from the plugin surface, so walk the
    # compression chain read-only ourselves (same rule as Hermes' _CHAIN_STEP_SQL, simplified);
    # the canonical-Bot-Chat check below still guards the result.
    with sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True) as conn:
        tip, seen = rows[0][0], {rows[0][0]}
        for _ in range(1000):
            row = conn.execute(_CHAIN_STEP_SQL, (tip,)).fetchone()
            if not row or row[0] in seen:
                break
            tip = row[0]
            seen.add(tip)
        valid = conn.execute("SELECT 1 FROM sessions WHERE id=? AND title='Bot Chat' AND hidden=1 AND archived=0", (tip,)).fetchone()
    if not valid:
        raise DeliveryError('Resolved session is not the active canonical Bot Chat')
    return tip


def gateway_host(home: Path) -> bool:
    """Only the actual profile gateway may own network workers, never CLI/Desktop."""
    import sys
    from hermes_constants import get_process_hermes_home
    from gateway.status import owns_gateway_runtime_lock
    return (any(sys.argv[i:i + 2] == ['gateway', 'run'] for i in range(len(sys.argv)))
            and Path(get_process_hermes_home()).resolve() == home.resolve()
            and owns_gateway_runtime_lock())


class Delivery:
    def __init__(self, home, settings, store, stop):
        self.home, self.settings, self.store, self.stop = Path(home), settings, store, stop

    def session(self):
        return resolve_session(self.home, self.settings.get('session_id'))

    def deliver(self, row, text):
        """One serialized call. After admission or uncertainty, NEVER try another route."""
        lock = open(self.store.root / 'delivery.lock', 'a')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._deliver(row, text)
        finally:
            lock.close()

    def _deliver(self, row, text):
        session_id = self.session()
        try:
            from tools.bot_live_delivery import find_canonical_owner  # Hermes <= 0.21
        except ImportError:
            # Hermes >= 0.22: the host gateway is the profile's Bot Chat authority.
            return self._deliver_authority(row, text, session_id)
        from tools.bot_live_delivery import find_canonical_live_owner, deliver_to_live_owner
        owner = find_canonical_owner(self.home)
        if owner:
            live = find_canonical_live_owner(self.home)
            if not live or live['session_id'] != session_id:
                raise DeliveryError('Bot Chat has an unsupported live owner; no turn submitted')
            self.store.finish_input(row['id'], 'delivering', 'mailbox')
            from .store import delivery_key
            deliver_to_live_owner(self.home, live, text,
                                  delivery_id=delivery_key(row['id'], row.get('attempt') or 0))
            # Persist acceptance and let the serial worker await the durable receipt.
            self.store.finish_input(row['id'], 'waiting', 'mailbox')
            return {'status': 'waiting', 'route': 'mailbox'}
        self.store.finish_input(row['id'], 'delivering', 'cli')
        return self.run_cli(session_id, text)

    def reset(self):
        """/new from Telegram: the same ``session.mutate reset`` Desktop/ACP send for /new.
        Returns a short user-facing line; never raises (a refusal changes nothing)."""
        try:
            from tools.bot_live_delivery import _authority_rpc, find_canonical_live_owner
        except ImportError:
            return 'This Hermes version cannot start a new chat from Telegram; use /new in the desktop app.'
        try:
            session_id = self.session()
        except Exception:
            return 'This bot has no Bot Chat yet, so there is nothing to reset.'
        try:
            live = find_canonical_live_owner(self.home)
        except Exception:
            live = None
        if not live:
            return 'Hermes is not running for this bot right now, so no new chat was started. Try again in a minute.'
        if live.get('session_id') and live['session_id'] != session_id:
            return 'This bot is attached to a different chat right now; no reset was done.'
        try:
            snap = _authority_rpc(self.home, 'session.resume', {'session_id': session_id})
            result = _authority_rpc(self.home, 'session.mutate', {
                'session_id': session_id, 'request_id': uuid.uuid4().hex,
                'expected_revision': snap['revision'], 'expected_generation': snap['execution_generation'],
                'operation': 'reset', 'payload': {}}) or {}
        except Exception as exc:
            reason = str(exc)[:60]
            if 'busy' in reason or 'executing' in reason or 'conflict' in reason:
                return 'I am still working on something, so no new chat was started. Send /new again once I have replied.'
            return f'Could not start a new chat ({type(exc).__name__}: {reason}). Nothing was changed.'
        if result.get('status') not in (None, 'ok', 'applied', 'committed'):
            return f"No new chat was started ({result.get('status')})."
        return 'New chat started. Earlier messages stay in the desktop history; I start fresh from here.'

    def _deliver_authority(self, row, text, session_id):
        """Hermes >= 0.22 delivery: admit the turn into the profile authority's durable FIFO
        (the same door `message_agent` uses). Falls back to the CLI only when no authority is
        reachable, which is decided BEFORE anything is admitted."""
        from tools.bot_live_delivery import (
            PreDialError, deliver_to_live_owner, find_canonical_live_owner, settle_held_delivery,
        )
        try:
            live = find_canonical_live_owner(self.home)
        except Exception:
            live = None  # authority not ready: discovery never admits, so the CLI is safe
        if not live:
            self.store.finish_input(row['id'], 'delivering', 'cli')
            return self.run_cli(session_id, text)
        if live.get('session_id') and live['session_id'] != session_id:
            raise DeliveryError('Bot Chat authority serves a different session; no turn submitted')
        from .store import delivery_key
        key = delivery_key(row['id'], row.get('attempt') or 0)
        self.store.finish_input(row['id'], 'delivering', 'mailbox')
        try:
            record = deliver_to_live_owner(self.home, live, text, delivery_id=key)
        except PreDialError as exc:
            # Died before the RPC went out: provably nothing admitted.
            raise DeliveryError(f'Bot Chat authority unreachable before admission ({type(exc).__name__})') from None
        except Exception as exc:
            from tools.bot_failure_reasons import HELD_NOT_SENT
            data = getattr(exc, 'data', None) or {}
            if type(exc).__name__ == 'GatewayRPCError' and str(exc) != HELD_NOT_SENT \
                    and data.get('admitted') is not True:
                # A RECEIVED refusal (not a transport failure): the authority admitted nothing.
                # admission_conflict = the authority can't target this Bot Chat right now (seen
                # after Hermes 0.22 when the chat's live route isn't a local one). Run the turn
                # through the CLI instead, unless another writer is mid-turn in the chat.
                if str(exc) == 'admission_conflict' and self.receipt(key) is None \
                        and not self._open_user_tail(session_id):
                    self.store.finish_input(row['id'], 'delivering', 'cli')
                    return self.run_cli(session_id, text)
                raise DeliveryError(f'Bot Chat refused the turn ({str(exc)[:60]}); nothing was sent') from None
            if str(exc) != HELD_NOT_SENT or data.get('admitted') is not False:
                raise  # outcome unknown: the worker parks it as waiting on the receipt
            record = settle_held_delivery(self.home, live, text, delivery_id=key)
        if record and record.get('refused'):
            raise DeliveryError('Bot Chat was busy with another writer; nothing was sent')
        self.store.finish_input(row['id'], 'waiting', 'mailbox')
        return {'status': 'waiting', 'route': 'mailbox'}

    def _open_user_tail(self, session_id):
        """True when the Bot Chat's last turn is a user message (someone is mid-turn)."""
        try:
            with sqlite3.connect(f"file:{self.home / 'state.db'}?mode=ro", uri=True, timeout=10) as db:
                r = db.execute("SELECT role FROM messages WHERE session_id=? AND role IN ('user','assistant') "
                               "ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
            return bool(r) and r[0] == 'user'
        except sqlite3.Error:
            return True  # unknown: never risk two writers

    def holds(self, receipt):
        """Hermes >= 0.22: does the authority still hold this admitted turn? None on older
        Hermes (caller keeps its lease comparison). Unreachable means unknown: keep waiting,
        never re-run a turn that may be executing."""
        import importlib
        mod = importlib.import_module('tools.bot_live_delivery')
        if hasattr(mod, 'find_canonical_owner') or not hasattr(mod, 'owner_holds_delivery'):
            return None  # Hermes <= 0.21 lease semantics
        try:
            return bool(mod.owner_holds_delivery(self.home, receipt))
        except Exception:
            return True

    def receipt(self, identity):
        from tools.bot_live_delivery import read_delivery_result
        return read_delivery_result(self.home, identity)

    def live_owner(self):
        """Current advertised Bot Chat consumer, or None when no Desktop window owns it."""
        from tools.bot_live_delivery import find_canonical_live_owner
        try:
            return find_canonical_live_owner(self.home)
        except Exception:
            return None  # Hermes >= 0.22 raises while the authority is unreachable

    def run_cli(self, session_id, text):
        """Public CLI; explicit profile, no shell, no approvals changed, no token in env."""
        query_dir = self.store.root / 'queries'
        query_dir.mkdir(mode=0o700, exist_ok=True)
        query = query_dir / f'{uuid.uuid4().hex}.txt'
        fd = os.open(query, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(text)
        env = os.environ.copy()
        env['HERMES_HOME'] = str(self.home)
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        # The worker may lead inside a --yolo / -z / YOLO-toggled Hermes process; never let that
        # host's approval bypass carry into phone-originated turns.
        env.pop('HERMES_YOLO_MODE', None)
        env.pop('HERMES_ACCEPT_HOOKS', None)
        command = [self.settings['hermes_executable'], '-p', self.settings['profile'],
                   'chat', '--resume', session_id, '--query-file', str(query), '--oneshot', '-Q']
        try:
            result = subprocess.run(command, cwd=str(self.home), env=env,
                                    capture_output=True, text=True,
                                    timeout=self.settings.get('turn_timeout_seconds', 1200))
            if result.returncode:
                # Never forward raw stderr/stdout: they may contain private context/credentials.
                raise DeliveryError(f'CLI exited {result.returncode}; inspect profile logs before resending')
            return {'status': 'settled', 'route': 'cli', 'reply': result.stdout.strip()}
        except subprocess.TimeoutExpired:
            raise DeliveryError(f"CLI timed out after {self.settings.get('turn_timeout_seconds', 1200)}s "
                                "and was stopped") from None
        finally:
            # User requested no deletion: retain query in private macOS Trash, not plugin source.
            trash = Path.home() / '.Trash' / 'telegram-mirror-queries'
            trash.mkdir(mode=0o700, parents=True, exist_ok=True)
            trash.chmod(0o700)
            shutil.move(str(query), str(trash / query.name))
