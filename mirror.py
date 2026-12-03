"""Profile-local mirror runtime: hooks enqueue; one gateway drains durable queues."""
from __future__ import annotations

import fcntl
import logging
import os
import threading
import time
from pathlib import Path

from .compat import Delivery, DeliveryError, gateway_host
from . import media
from .store import Store, delivery_key, marker, split_media
from .transport import APIError, Telegram
from .progress import Progress

log = logging.getLogger('telegram-mirror')


class Mirror:
    def __init__(self, home: Path, settings: dict, *, api=None, delivery=None):
        self.home, self.settings = Path(home).resolve(), settings
        # A private destination must be an allowlisted user; a group destination (negative id) is
        # allowed only when the profile opts into group chats via chat_types.
        group_ok = int(settings['chat_id']) < 0 and set(settings.get('chat_types') or ['private']) - {'private'}
        if int(settings['chat_id']) not in settings['allowlist'] and not group_ok:
            raise ValueError('Private destination must be in allowlist')
        self.store = Store(self.home / 'plugin-data' / 'telegram-mirror')
        self.stop = threading.Event()
        self.api = api
        self.delivery = delivery or Delivery(self.home, settings, self.store, self.stop)
        self._lock = None
        self._threads = []
        self.progress = Progress(self)
        self.bridge = None

    def on_turn(self, session_id=None, turn_id=None, user_message='', assistant_response='', **kwargs):
        """No network or subprocess: bounded local transaction survives oneshot exit."""
        if session_id != self.delivery.session():
            return False
        if not turn_id:
            log.warning('telegram-mirror ignored hook lacking a stable turn_id')
            return False
        if not isinstance(user_message, str) or not isinstance(assistant_response, str):
            log.warning('telegram-mirror ignored non-text hook payload')
            return False
        return self.store.record_turn(
            f'{session_id}:{turn_id}', user_message, assistant_response,
            self.settings['user_label'], self.settings['bot_label'],
        )

    def status(self):
        heartbeat = self.store.get('heartbeat', {})
        healthy = time.time() - heartbeat.get('time', 0) < 60
        last_poll = self.store.get('last_poll_ok', 0) or 0
        poll_health = 'OK' if time.time() - last_poll < 60 else 'not confirmed'
        poll_error = self.store.get('poll_error')
        return (f"{self.settings['bot_label']} Telegram mirror\n"
                f"Mirror worker: {'running' if healthy else 'offline or starting'}\n"
                f"Telegram polling: {poll_error or poll_health}\n"
                f"Bot Chat: {self.delivery.session()}\n"
                f"Queues: {self.store.summary()}\n"
                "Text, photos, voice memos and files enter the same Bot Chat. /start, /status, /unhold and /new stay local.\n"
                "Uncertain delivery is held for inspection, never automatically replayed; /unhold releases the queue.")

    def _who(self, sender: dict) -> str:
        """Group sender tag from the configured id->name map (members can rename themselves on
        Telegram, so a display name could impersonate someone); falls back to the id."""
        names = self.settings.get('member_names') or {}
        uid = sender.get('id')
        return names.get(uid) or names.get(str(uid)) or f'user {uid}'

    def handle_update(self, update: dict):
        """The poller and synthetic integration test both call this exact admission path."""
        uid = update.get('update_id')
        if type(uid) is not int:
            return None
        msg = update.get('message') or {}
        sender = msg.get('from') or {}
        chat = msg.get('chat') or {}
        if (sender.get('id') not in self.settings['allowlist']
                or sender.get('is_bot', False)
                or chat.get('id') != self.settings['chat_id']
                or chat.get('type') not in (self.settings.get('chat_types') or ['private'])):
            # Numeric ids only (no names or text), so a new member or group can be allowlisted.
            log.warning('telegram-mirror ignored unauthorized or unsupported update '
                        '(from=%s chat=%s type=%s)', sender.get('id'), chat.get('id'), chat.get('type'))
            self.store.accept(uid, None)
            return None
        text = msg.get('text')
        if chat.get('type') != 'private' and isinstance(text, str) and text.strip():
            # Shared group chat: tell the agent who is speaking.
            text = f'[{self._who(sender)}] {text}'
        if (not isinstance(text, str) or not text.strip()) and media.describe(msg):
            try:
                kind, path = media.fetch(self.api, msg, self.store.root)
            except RuntimeError as exc:
                return self.store.accept(uid, '', str(exc))
            except Exception as exc:
                tb = exc.__traceback__
                while tb and tb.tb_next:
                    tb = tb.tb_next
                where = f"{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}" if tb else '?'
                log.warning('telegram-mirror media download failed: %s at %s', type(exc).__name__, where)
                # Network blips (the Mini's Wi-Fi) used to lose the attachment for good. For a
                # transport-level failure, do NOT admit the update: the offset stays put, the poll
                # loop backs off and Telegram redelivers it (file_ids stay valid). Give up after 30 min.
                if type(exc).__name__ == 'UncertainSend':
                    pending = self.__dict__.setdefault('_media_retry', {})
                    first = pending.setdefault(uid, time.time())
                    if time.time() - first < 1800:
                        raise
                    pending.pop(uid, None)
                return self.store.accept(uid, '', 'Could not download that attachment; please try again.')
            text = media.compose(kind, path, msg.get('caption'), self.settings.get('stt_model', 'base'))
            if chat.get('type') != 'private':
                text = f'[{self._who(sender)}] {text}'
            return self.store.accept(uid, text, None, message_id=msg.get('message_id'))
        if not isinstance(text, str) or not text.strip():
            return self.store.accept(uid, '', 'This mirror accepts text, photos, voice memos and files.')
        command = text.split(maxsplit=1)[0].split('@', 1)[0]
        if command in {'/new', '/reset', '/clear'}:
            reply = self.delivery.reset() if callable(getattr(self.delivery, 'reset', None)) else \
                'This mirror cannot start a new chat.'
            return self.store.accept(uid, text, reply, message_id=msg.get('message_id'))
        if command == '/unhold':
            n = self.store.release_held()
            return self.store.accept(uid, text, f'Released {n} held turn(s). Resend anything that still matters.',
                                     message_id=msg.get('message_id'))
        return self.store.accept(uid, text, self.status() if command in {'/start', '/status'} else None,
                                 message_id=msg.get('message_id'))

    DEFAULT_RECEIPTS = {'seen': '👀', 'delivered': '👍', 'problem': '😢'}

    def receipt_emojis(self):
        conf = self.settings.get('receipts', True)
        if conf is False:
            return None
        emojis = dict(self.DEFAULT_RECEIPTS)
        if isinstance(conf, dict):
            emojis.update({k: v for k, v in conf.items() if k in emojis and isinstance(v, str)})
        return emojis

    def react_one(self):
        """Update one receipt reaction (one rate slot). Best effort: failures never retry-loop."""
        emojis = self.receipt_emojis()
        if not emojis:
            return False
        row = self.store.claim_reaction(emojis)
        if not row:
            return False
        self.store.set('next_send_at', time.time() + 1.05)
        try:
            self.api.call('setMessageReaction', {
                'chat_id': self.settings['chat_id'], 'message_id': row['tg_message_id'],
                'reaction': [{'type': 'emoji', 'emoji': row['want']}]})
            self.progress.audit('reaction', row['id'], row['tg_message_id'], 'ok')
        except APIError as exc:
            if exc.code == 429:
                self.store.set('next_send_at', time.time() + max(1.05, exc.retry_after))
                return True
            self.progress.audit('reaction', row['id'], row['tg_message_id'], f'API {exc.code}')
        except Exception:
            self.progress.audit('reaction', row['id'], row['tg_message_id'], 'uncertain')
        # Mark even on non-429 failure: receipts are cosmetic and must never block the outbox.
        self.store.mark_reaction(row['id'], row['want'])
        return True

    def send_one(self):
        # A single gateway sender owns ALL outbound calls, across every hook process.
        # Persist the rate gate so hot reload/restart cannot reset the per-chat budget.
        if time.time() < self.store.get('next_send_at', 0):
            return False
        typing = self.progress.typing_due()
        if typing:
            self.store.set('next_send_at', time.time() + 1.05)
            try:
                accepted = self.api.call('sendChatAction', {'chat_id': self.settings['chat_id'], 'action': 'typing'})
                if accepted is not True:
                    raise RuntimeError('Typing not accepted')
                self.progress.audit('typing', typing, None, 'ok')
            except Exception:
                self.progress.typing_failed(typing)
                self.progress.audit('typing', typing, None, 'failed')
            return True
        if self.react_one():
            return True
        row = self.store.claim_output()
        if not row:
            return False
        if row['kind'] not in ('voice', 'document') and 'MEDIA:' in (row['body'] or ''):
            row = self._extract_media(row)
            if row is None:
                return True
        try:
            self.store.set('next_send_at', time.time() + 1.05)
            if row['kind'] in ('voice', 'document'):
                try:
                    result = self.api.send_file(row['body'], row['kind'] == 'voice', self.media_roots())
                except ValueError:
                    self.store.finish_output(row['seq'], 'failed', error='Attachment unavailable')
                    self.progress.audit(row['kind'], row['id'], None, 'unavailable')
                    return True
            else:
                result = self.api.send(row['body'], html=row['html'], message_id=row['message_id'])
        except APIError as exc:
            if exc.code == 400 and row['html'] and any(s in exc.description.lower() for s in ("parse entities", "unsupported start tag", "can't find end tag")):
                # Explicit rejection means safe to retry as plain text, in the next rate slot.
                with self.store.tx() as db:
                    db.execute("UPDATE outbox SET html=NULL,status='pending' WHERE seq=?", (row['seq'],))
                self.progress.audit('html_fallback', row['id'], row['message_id'], 'rejected')
            elif exc.code == 400 and row['message_id'] and 'message is not modified' in exc.description:
                self.store.finish_output(row['seq'], 'sent', message_id=row['message_id'], revision=row['revision'])
                self.progress.audit('edit', row['id'], row['message_id'], 'unchanged')
            elif exc.code == 429 and row['attempts'] < 8:
                self.store.set('next_send_at', time.time() + max(1.05, exc.retry_after))
                self.store.finish_output(row['seq'], 'pending', error='Telegram rate limited',
                                         message_id=row['message_id'], delay=max(1, exc.retry_after))
            else:
                status = 'uncertain' if exc.code >= 500 else 'failed'
                self.store.finish_output(row['seq'], status, message_id=row['message_id'], error=f'Telegram API {exc.code}')
                self.progress.audit('edit' if row['message_id'] else row['kind'], row['id'], row['message_id'], f'API {exc.code}')
        except Exception:
            self.store.finish_output(row['seq'], 'uncertain', message_id=row['message_id'], error='Network outcome unknown; no automatic resend')
        else:
            self.store.finish_output(row['seq'], 'sent', message_id=result['message_id'], revision=row['revision'])
            self.progress.audit('edit' if row['message_id'] else row['kind'], row['id'], result['message_id'], 'ok')
            log.info('telegram-mirror sent message_id=%s', result['message_id'])
        return True

    def _extract_media(self, row):
        """Sender-side safety net: rows queued by hook processes running older code may still
        carry raw MEDIA: tags. Strip them, queue real attachments, then send the clean text."""
        body, files = split_media(row['body'])
        html = split_media(row['html'])[0] if row['html'] else row['html']
        with self.store.tx() as db:
            for index, (path, voice) in enumerate(files):
                db.execute("INSERT OR IGNORE INTO outbox(id,body,html,kind,created,ready) VALUES (?,?,?,?,?,?)",
                           (f"{row['id']}:media{index}", path, None, 'voice' if voice else 'document', time.time(), 0))
            if not body.strip():
                db.execute("UPDATE outbox SET status='sent', body=?, html=NULL WHERE seq=?", (body, row['seq']))
                return None
            db.execute("UPDATE outbox SET body=?, html=? WHERE seq=?", (body, html or None, row['seq']))
        row = dict(row)
        row['body'], row['html'] = body, html or None
        return row

    def media_root(self):
        """Hermes writes TTS/media into the shared ~/.hermes cache, not only the profile home."""
        return self.home.parent.parent if self.home.parent.name == 'profiles' else self.home

    def media_roots(self):
        """Hermes home plus folders this profile opted into via `media_roots` in mirror.yaml
        (e.g. cameras: ~/Movies for CCTV stills). Default unchanged: Hermes home only."""
        return [self.media_root(), *(self.settings.get('media_roots') or [])]

    def deliver_one(self):
        row = self.store.claim_input()
        if not row:
            return False
        try:
            result = self.delivery.deliver(row, marker(row))
            if result['status'] == 'settled':
                self.store.reply_once(row['id'], result.get('reply', ''), self.settings['bot_label'])
            elif result['status'] != 'waiting':
                self._heal_turn(row['id'], 'the delivery layer returned an unexpected result')
        except DeliveryError as exc:
            # Every DeliveryError is a KNOWN outcome: raised before anything was submitted (no
            # Bot Chat, unsupported owner) or after the CLI process ended (clean failure,
            # timeout kill). Nothing is still running: fail this turn visibly, never replay it,
            # and keep the queue moving. Holding here is what silently wedged bots for hours.
            self._heal_turn(row['id'], str(exc))
        except Exception as exc:
            # Class + location only: messages may carry private context.
            tb = exc.__traceback__
            while tb and tb.tb_next:
                tb = tb.tb_next
            where = f"{tb.tb_frame.f_code.co_filename.rsplit('/', 1)[-1]}:{tb.tb_lineno}" if tb else '?'
            reason = str(exc)[:80] if type(exc).__name__ == 'GatewayRPCError' else ''  # bounded reason code
            if isinstance(exc, AttributeError):
                import re as _re
                m = _re.search(r"has no attribute '(\w+)'", str(exc))
                reason = f'attr={m.group(1)}' if m else ''  # an identifier, never message content
            chain, t = [], exc.__traceback__
            while t:
                chain.append(f"{t.tb_frame.f_code.co_filename.rsplit('/', 1)[-1]}:{t.tb_lineno}")
                t = t.tb_next
            log.warning('telegram-mirror delivery raised %s at %s %s via %s', type(exc).__name__, where, reason,
                        ' > '.join(chain[-12:]))
            with self.store.tx() as db:
                cur = db.execute("SELECT route,status FROM inbox WHERE id=?", (row['id'],)).fetchone()
            if cur and cur['status'] in ('settled', 'failed'):
                pass
            elif cur and cur['route'] == 'mailbox':
                # A ticket may exist: the durable receipt / owner check decides, never a guess.
                self.store.finish_input(row['id'], 'waiting', error='Delivery raised; awaiting receipt')
            else:
                # CLI route: subprocess.run has returned or raised, so the turn is not running.
                self._heal_turn(row['id'], 'the mirror hit an internal error while running it')
        return True

    OWNER_GRACE_SECONDS = 120

    def check_receipts(self):
        """Resolve mailbox turns from their durable receipt, or from proof the owner is gone.

        A Desktop window that claimed a turn and then closed/crashed never writes a receipt;
        before this, that row sat in 'waiting' forever and silently blocked the bot."""
        with self.store.tx() as db:
            rows = db.execute("SELECT id,attempt FROM inbox WHERE route='mailbox' AND status IN ('waiting','uncertain','delivering')").fetchall()
        lost = getattr(self, '_owner_lost_since', None)
        if lost is None:
            lost = self._owner_lost_since = {}
        for row in rows:
            ident = row['id']
            receipt = self.delivery.receipt(delivery_key(ident, row['attempt'] or 0))
            if receipt and receipt['status'] == 'settled':
                self.store.reply_once(ident, receipt.get('reply', ''), self.settings['bot_label'])
                lost.pop(ident, None)
                continue
            if receipt and receipt['status'] == 'cancelled':
                # The owner stopped it on purpose in Desktop: respect that, never resume.
                self._fail_turn(ident, 'it was cancelled in the Desktop chat', resumable=False)
                lost.pop(ident, None)
                continue
            if receipt and receipt['status'] in {'failed', 'ambiguous'}:
                self._heal_turn(ident, f"the Desktop chat reported {receipt['status']}")
                lost.pop(ident, None)
                continue
            if receipt is None:
                # No ticket was ever written: the turn provably never started. Safe to re-queue.
                self.store.finish_input(ident, 'pending', error=None)
                lost.pop(ident, None)
                continue
            held = getattr(self.delivery, 'holds', lambda r: None)(receipt)
            if isinstance(held, bool):
                owned = held
            else:
                live = self.delivery.live_owner()
                owned = bool(live) and live.get('lease_id') == receipt.get('lease_id') \
                    and live.get('live_session_id') == receipt.get('live_session_id')
            if owned:
                lost.pop(ident, None)
                continue
            since = lost.setdefault(ident, time.time())
            if time.time() - since < self.OWNER_GRACE_SECONDS:
                continue
            lost.pop(ident, None)
            if receipt['status'] == 'queued':
                # Never claimed, and its owner is gone (a new lease can never claim it): re-run it.
                log.warning('telegram-mirror re-queued an unclaimed turn whose Desktop owner left')
                self.store.finish_input(ident, 'pending', error='Desktop owner left before starting; re-queued')
            else:
                self._heal_turn(ident, 'the Desktop chat that was running it closed before finishing')

    MAX_RESUMES = 2
    RESUME_DELAYS = (20, 120)

    def _heal_turn(self, ident, why):
        """Self-healing: an interrupted or failed turn resumes on its own, in the same Bot Chat
        session, with a note telling the agent to check what already happened and not redo it.
        Only after MAX_RESUMES does the owner hear about it, and later messages never wait on it."""
        attempt = self.store.attempt_of(ident)
        if attempt < self.MAX_RESUMES:
            delay = self.RESUME_DELAYS[min(attempt, len(self.RESUME_DELAYS) - 1)]
            self.store.schedule_resume(ident, why, delay)
            log.warning('telegram-mirror turn interrupted (%s); auto-resume %d/%d in %ds',
                        why, attempt + 1, self.MAX_RESUMES, delay)
            return
        self._fail_turn(ident, why)

    def _fail_turn(self, ident, why, resumable=True):
        """Give up visibly. Never blocks later messages."""
        self.store.finish_input(ident, 'failed', error=why)
        tried = (f" I retried it {self.MAX_RESUMES} times on my own and it still didn't finish."
                 if resumable and self.MAX_RESUMES else '')
        self.store.enqueue_text(f"inbound:{ident}:interrupted",
                                f"😢 {self.settings['bot_label']}: one earlier request didn't finish ({why}).{tried} "
                                "Later messages continue; resend it if it still matters.")
        log.warning('telegram-mirror turn gave up: %s', why)

    def start(self):
        if self.settings.get('host', 'gateway') != 'gateway':
            return
        # Startup may discover plugins before the gateway obtains its runtime lock.
        # This launcher does no network work until BOTH the host gate and flock pass.
        import sys
        from hermes_constants import get_process_hermes_home
        if not any(sys.argv[i:i + 2] == ['gateway', 'run'] for i in range(len(sys.argv))):
            return
        if Path(get_process_hermes_home()).resolve() != self.home:
            return
        self._thread(self._lead, 'telegram-mirror-leader')

    def _thread(self, fn, name):
        thread = threading.Thread(target=fn, name=name, daemon=True)
        self._threads.append(thread)
        thread.start()

    def _acquire_leader(self):
        """A hot-reloaded instance waits until the previous instance fully drains."""
        lock = open(self.store.root / 'poller.lock', 'a')
        while not self.stop.is_set():
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lock
            except BlockingIOError:
                self.stop.wait(0.25)
        lock.close()
        return None

    def _lead(self, *, standalone=False):
        while not standalone and not self.stop.is_set() and not gateway_host(self.home):
            self.stop.wait(1)
        if self.stop.is_set():
            return
        lock = self._acquire_leader()
        if lock is None:
            return
        self._lock = lock
        try:
            for ident in self.store.recover() or []:
                self._heal_turn(ident, 'interrupted by a mirror restart')
            self.api = self.api or Telegram(self.settings['keychain_service'],
                                           self.settings['keychain_account'], self.settings['chat_id'])
            me = self.api.call('getMe')
            expected = self.settings.get('bot_username')
            if expected and me.get('username', '').lower() != expected.lstrip('@').lower():
                raise RuntimeError('Keychain bot identity does not match configuration')
            if self.api.call('getWebhookInfo').get('url'):
                raise RuntimeError('An existing webhook conflicts with long polling')
            self.store.set('bot', {'id': me['id'], 'username': me['username']})
            self.store.set('startup_error', None)
            self.store.set('worker_error', None)  # Clear stale error on healthy startup
            self._thread(self._poll, 'telegram-mirror-poll')
            self._thread(self._deliver_loop, 'telegram-mirror-deliver')
            self._thread(self._send_loop, 'telegram-mirror-send')
            log.info('telegram-mirror worker leader pid=%s', os.getpid())
            
            # Supervise critical threads: poll, deliver, send
            poll_thread = next((t for t in self._threads if 'poll' in t.name), None)
            deliver_thread = next((t for t in self._threads if 'deliver' in t.name), None)
            send_thread = next((t for t in self._threads if 'send' in t.name), None)
            
            while not self.stop.is_set():
                self.store.set('heartbeat', {'pid': os.getpid(), 'time': time.time()})
                
                # Check critical worker liveness
                if poll_thread and not poll_thread.is_alive():
                    log.error('telegram-mirror poll thread died, initiating controlled shutdown')
                    if not self.store.get('worker_error'):
                        self.store.set('worker_error', 'Poll thread exited unexpectedly')
                    self.stop.set()
                    break
                if deliver_thread and not deliver_thread.is_alive():
                    log.error('telegram-mirror deliver thread died, initiating controlled shutdown')
                    if not self.store.get('worker_error'):
                        self.store.set('worker_error', 'Deliver thread exited unexpectedly')
                    self.stop.set()
                    break
                if send_thread and not send_thread.is_alive():
                    log.error('telegram-mirror send thread died, initiating controlled shutdown')
                    if not self.store.get('worker_error'):
                        self.store.set('worker_error', 'Send thread exited unexpectedly')
                    self.stop.set()
                    break
                
                self.stop.wait(5)
        except Exception as exc:
            import traceback
            tb = traceback.extract_tb(exc.__traceback__)
            where = f'{os.path.basename(tb[-1].filename)}:{tb[-1].lineno}' if tb else '?'
            # Class + location only: messages may carry the token or a token-bearing URL.
            log.error('telegram-mirror worker startup failed (%s at %s); check Keychain, bot identity and webhook configuration',
                      type(exc).__name__, where)
            self.store.set('startup_error', f'Worker startup failed ({type(exc).__name__} at {where}); no credential details logged')
        finally:
            # Do NOT release leadership while a worker may still be inside an HTTP/CLI call.
            # Normal process exit releases flock. Unload retains it until all workers finish.
            self.stop.set()
            for thread in self._threads:
                if thread is not threading.current_thread():
                    thread.join(timeout=self.settings.get('turn_timeout_seconds', 1200) + 40)
            lock.close()
            self._lock = None

    def _poll(self):
        while not self.stop.is_set():
            try:
                updates = self.api.call('getUpdates', {
                    'offset': self.store.offset(), 'timeout': self.settings.get('long_poll_seconds', 20),
                    'limit': 100, 'allowed_updates': ['message'],
                }, timeout=self.settings.get('long_poll_seconds', 20) + 10)
                for update in updates:
                    if self.stop.is_set():
                        break
                    self.handle_update(update)
                self.store.set('last_poll_ok', time.time())
                self.store.set('poll_error', None)
            except APIError as exc:
                self.store.set('poll_error', f'Telegram API {exc.code}')
                if exc.code in {401, 409}:
                    log.error('telegram-mirror polling stopped: credential or competing consumer error')
                    self.store.set('worker_error', f'Poll thread exited on API {exc.code}')
                    self.stop.set()
                    return
                self.stop.wait(max(5, exc.retry_after))
            except Exception as exc:
                # Exception class names carry no credentials (transport strips URLs), and they
                # separate network trouble (UncertainSend) from local SQLite lock contention.
                kind = type(exc).__name__
                detail = 'database locked' if 'locked' in str(exc).lower() and 'sqlite' in type(exc).__module__ else kind
                log.warning('telegram-mirror poll failed: %s', detail)
                try:
                    self.store.set('poll_error', f'Polling failed ({detail})')
                except Exception:
                    pass
                self.stop.wait(5)

    def _deliver_loop(self):
        while not self.stop.is_set():
            try:
                self.check_receipts()
                self.deliver_one()
            except Exception:
                log.warning('telegram-mirror delivery worker needs inspection')
            self.stop.wait(1)

    def _send_loop(self):
        while not self.stop.is_set():
            try:
                active = self.send_one()
            except Exception:
                log.warning('telegram-mirror outbox worker needs inspection')
                active = False
            self.stop.wait(0.1 if active else 0.5)

    def close(self):
        if self.bridge:
            self.bridge.close()
        self.stop.set()
