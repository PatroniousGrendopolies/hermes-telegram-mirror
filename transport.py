"""Minimal Bot API transport. Credentials remain in memory, never in diagnostics."""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request


def scrub(value: object, token: str = "") -> str:
    text = str(value)
    if token:
        for secret in (token, urllib.parse.quote(token, safe="")):
            text = text.replace(secret, "[REDACTED]")
    return re.sub(r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b", "[REDACTED]", text)


def chunks(text: str, limit: int = 4000) -> list[str]:
    """Conservative UTF-16 limit, including astral emoji; preserve exact text."""
    if limit < 2:
        raise ValueError("chunk limit must be at least 2")
    result, start, units = [], 0, 0
    for i, char in enumerate(text):
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > limit:
            result.append(text[start:i])
            start, units = i, 0
        units += size
    if start < len(text):
        result.append(text[start:])
    return result


class APIError(Exception):
    def __init__(self, code: int, description: str, retry_after: int = 0):
        self.code = code
        self.retry_after = max(0, retry_after)
        self.description = scrub(description)
        super().__init__(f"Telegram API {code}: {self.description}")


class UncertainSend(Exception):
    """The server may have accepted the request. Never automatically resend."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Telegram:
    def __init__(self, service: str, account: str, chat_id: int):
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", service,
             "-a", account, "-w"], capture_output=True, timeout=10,
        )
        if result.returncode:
            raise RuntimeError("Telegram mirror Keychain lookup failed")
        self._token = result.stdout.decode().strip()
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", self._token):
            raise RuntimeError("Telegram mirror Keychain item has invalid format")
        self.chat_id = int(chat_id)
        # Do not send the token through environment-configured HTTP proxies.
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(),
        )

    def call(self, method: str, payload: dict | None = None, timeout: float = 5):
        if method not in {"getMe", "getUpdates", "getWebhookInfo", "sendMessage", "editMessageText", "sendChatAction",
                          "setMessageReaction", "getFile"}:
            raise ValueError("Unsupported Telegram API method")
        payload = dict(payload or {})
        if method in {"sendMessage", "editMessageText", "sendChatAction", "setMessageReaction"}:
            if int(payload.get("chat_id", 0)) != self.chat_id:
                raise ValueError("Telegram destination is not configured chat")
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/{method}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            try:
                with self._opener.open(request, timeout=timeout) as response:
                    data = json.load(response)
            except urllib.error.HTTPError as exc:
                try:
                    data = json.loads(exc.read())
                except Exception:
                    raise UncertainSend("Telegram returned an unreadable HTTP response") from None
            if not isinstance(data, dict):
                raise UncertainSend("Telegram returned an invalid response")
            if not data.get("ok"):
                raise APIError(
                    int(data.get("error_code", 0)),
                    scrub(data.get("description", "request failed"), self._token),
                    int((data.get("parameters") or {}).get("retry_after", 0)),
                )
            return data["result"]
        except (APIError, UncertainSend):
            raise
        except Exception as exc:
            # urllib exceptions include the credential-bearing URL. Never expose them: log class
            # names only (outer + reason), so getFile/network failures are diagnosable.
            reason = getattr(exc, 'reason', None)
            logging.getLogger(__name__).warning(
                'telegram %s failed: %s/%s', method, type(exc).__name__, type(reason).__name__ if reason is not None else '-')
            raise UncertainSend("Telegram network outcome unknown") from None

    def download(self, file_path: str, dest, max_bytes: int, timeout: float = 60):
        """Stream a getFile result to disk (0600), bounded, token never surfaced."""
        if not file_path or ".." in file_path or file_path.startswith("/"):
            raise RuntimeError("Telegram returned an unusable file path")
        request = urllib.request.Request(
            f"https://api.telegram.org/file/bot{self._token}/{file_path}", method="GET")
        try:
            with self._opener.open(request, timeout=timeout) as response:
                fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                total = 0
                with os.fdopen(fd, "wb") as out:
                    while True:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise RuntimeError("file exceeded size limit")
                        out.write(chunk)
        except RuntimeError:
            try:
                os.remove(dest)
            except OSError:
                pass
            raise RuntimeError("That file was too large to download.") from None
        except Exception as exc:
            reason = getattr(exc, 'reason', None)
            logging.getLogger(__name__).warning(
                'telegram file download failed: %s/%s', type(exc).__name__, type(reason).__name__ if reason is not None else '-')
            try:
                os.remove(dest)
            except OSError:
                pass
            raise RuntimeError("Could not download that file from Telegram.") from None

    def send_file(self, path: str, voice: bool, root, max_bytes: int = 50 * 1024 * 1024) -> dict:
        """Multipart upload for a file inside an allowed root only (Hermes home, plus any extra
        `media_roots` the profile opts into in mirror.yaml). Images go as sendPhoto so they show
        inline, mp4/mov as sendVideo, everything else as sendDocument."""
        from pathlib import Path
        import uuid
        real = Path(path).expanduser().resolve()
        roots = [Path(r).expanduser().resolve() for r in (root if isinstance(root, (list, tuple)) else [root])]
        if not real.is_file() or not any(real.is_relative_to(r) for r in roots):
            raise ValueError("Attachment is missing or outside the allowed folders")
        size = real.stat().st_size
        if size > max_bytes:
            raise ValueError("Attachment exceeds Telegram size limit")
        ext = real.suffix.lower()
        if voice:
            method, field = "sendVoice", "voice"
        elif ext in (".jpg", ".jpeg", ".png", ".webp") and size <= 10 * 1024 * 1024:
            method, field = "sendPhoto", "photo"   # Telegram photo limit 10 MB; bigger stills go as files
        elif ext in (".mp4", ".mov", ".m4v"):
            method, field = "sendVideo", "video"
        else:
            method, field = "sendDocument", "document"
        boundary = uuid.uuid4().hex
        name = re.sub(r'[^A-Za-z0-9._-]', '_', real.name)
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{self.chat_id}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
                f'Content-Type: application/octet-stream\r\n\r\n').encode() + real.read_bytes() + f'\r\n--{boundary}--\r\n'.encode()
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/{method}", data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST")
        try:
            try:
                with self._opener.open(request, timeout=60) as response:
                    data = json.load(response)
            except urllib.error.HTTPError as exc:
                try:
                    data = json.loads(exc.read())
                except Exception:
                    raise UncertainSend("Telegram returned an unreadable HTTP response") from None
            if not isinstance(data, dict):
                raise UncertainSend("Telegram returned an invalid response")
            if not data.get("ok"):
                raise APIError(int(data.get("error_code", 0)), scrub(data.get("description", "request failed"), self._token),
                               int((data.get("parameters") or {}).get("retry_after", 0)))
        except (APIError, UncertainSend):
            raise
        except Exception:
            raise UncertainSend("Telegram network outcome unknown") from None
        result = data["result"]
        if result.get("chat", {}).get("id") != self.chat_id or not isinstance(result.get("message_id"), int):
            raise UncertainSend("Telegram attachment receipt did not match requested target")
        return result

    def send(self, text: str, html: str | None = None, message_id: int | None = None) -> dict:
        text = scrub(text, self._token)
        payload = {
            "chat_id": self.chat_id, "text": scrub(html, self._token) if html else text,
            "link_preview_options": {"is_disabled": True},
        }
        if html:
            payload['parse_mode'] = 'HTML'
        if message_id is not None:
            payload['message_id'] = message_id
        else:
            payload.update(disable_notification=False, protect_content=False)
        result = self.call('editMessageText' if message_id is not None else 'sendMessage', payload)
        if (result.get("chat", {}).get("id") != self.chat_id
                or result.get("text", '').strip() != text.strip() or not isinstance(result.get("message_id"), int)):
            raise UncertainSend("Telegram message receipt did not match requested target/text")
        return result
