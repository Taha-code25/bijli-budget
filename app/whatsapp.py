"""WhatsApp Cloud API (Meta) client + webhook helpers.

Note on Meta's 24-hour rule: free-form messages (text/buttons/lists) can only be sent within
24h of the user's last message. The nightly check-in reply keeps that window open for the
morning update. For users who go quiet, send an approved *template* (see send_template).

Security notes:
- Every webhook POST must carry a valid X-Hub-Signature-256 (HMAC of the body with the app secret).
- Only messages addressed to our own phone number ID are accepted.
- Media is only downloaded from Meta's CDN hosts, only as JPEG/PNG/WebP, and never above
  MAX_MEDIA_BYTES; the bytes must actually look like an image. The access token is only ever
  sent to graph.facebook.com and those CDN hosts.
"""
import hashlib
import hmac
import logging
import re
from dataclasses import dataclass

import httpx

from app.config import get_settings

log = logging.getLogger(__name__)

MAX_MEDIA_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 1000
ALLOWED_MEDIA_MIME = {"image/jpeg", "image/png", "image/webp"}
_MEDIA_HOST_SUFFIXES = (".fbsbx.com", ".facebook.com", ".fbcdn.net", ".whatsapp.net")
_WA_ID = re.compile(r"\d{6,15}")
_MEDIA_ID = re.compile(r"[A-Za-z0-9_.\-]{1,128}")
_REPLY_ID = re.compile(r"[a-z0-9_]{1,32}")


class MediaError(Exception):
    """The media could not be fetched safely (wrong type, too big, unexpected host, network)."""


@dataclass
class Incoming:
    wa_id: str
    message_id: str
    kind: str                 # text | image | reply | other
    text: str = ""            # text body, or the reply id for button/list replies
    media_id: str | None = None
    mime: str | None = None
    name: str | None = None   # WhatsApp profile name (used once for a greeting, never stored)


def verify_signature(raw_body: bytes, header: str | None) -> bool:
    s = get_settings()
    if not s.whatsapp_app_secret:
        # Development only: production refuses to start without the secret (see main.py).
        return not s.is_production
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(s.whatsapp_app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[7:])


def parse_webhook(payload: dict) -> list[Incoming]:
    """Turn a webhook body into messages, dropping anything malformed or not addressed to us."""
    out: list[Incoming] = []
    our_phone_id = get_settings().whatsapp_phone_number_id
    for entry in _list(_dict(payload).get("entry")):
        for change in _list(_dict(entry).get("changes")):
            value = _dict(_dict(change).get("value"))
            to_id = _dict(value.get("metadata")).get("phone_number_id")
            if our_phone_id and to_id != our_phone_id:
                log.warning("ignored webhook for a different phone number id")
                continue
            names = {_dict(c).get("wa_id"): _dict(_dict(c).get("profile")).get("name")
                     for c in _list(value.get("contacts"))}
            for m in _list(value.get("messages")):
                try:
                    msg = _parse_message(m, names)
                except (KeyError, TypeError, AttributeError, ValueError):
                    msg = None
                if msg:
                    out.append(msg)
    return out


def _dict(x) -> dict:
    return x if isinstance(x, dict) else {}


def _list(x) -> list:
    return x if isinstance(x, list) else []


def _parse_message(m: dict, names: dict) -> Incoming | None:
    wa_id, mid, t = str(m.get("from") or ""), str(m.get("id") or ""), m.get("type")
    if not _WA_ID.fullmatch(wa_id) or not mid or len(mid) > 128:
        return None
    msg = Incoming(wa_id=wa_id, message_id=mid, kind="other", name=_safe_name(names.get(wa_id)))
    if t == "text":
        msg.kind, msg.text = "text", str(m["text"].get("body", ""))[:MAX_TEXT_CHARS]
    elif t == "image":
        msg.kind, msg.media_id, msg.mime = "image", m["image"]["id"], m["image"].get("mime_type")
    elif t == "document" and "pdf" not in (m["document"].get("mime_type") or ""):
        msg.kind, msg.media_id, msg.mime = "image", m["document"]["id"], m["document"].get("mime_type")
    elif t == "interactive":
        i = m["interactive"]
        reply = i.get("button_reply") or i.get("list_reply") or {}
        msg.kind, msg.text = "reply", str(reply.get("id", ""))
    elif t == "button":  # quick-reply button on a template message
        msg.kind, msg.text = "reply", str(m["button"].get("payload", ""))
    if msg.kind == "reply" and not _REPLY_ID.fullmatch(msg.text.lower()):
        msg.kind, msg.text = "text", msg.text[:MAX_TEXT_CHARS]  # unknown ids are treated as plain text
    if msg.media_id is not None and not _MEDIA_ID.fullmatch(str(msg.media_id)):
        return None
    return msg


def _safe_name(name) -> str | None:
    """First word of the profile name, without WhatsApp formatting characters."""
    if not isinstance(name, str) or not name.strip():
        return None
    first = re.sub(r"[*_~`{}<>\\]", "", name.strip().split()[0])[:30]
    return first or None


def _sniff_image(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class WhatsAppClient:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        s = get_settings()
        self.base = f"https://graph.facebook.com/{s.whatsapp_api_version}"
        self.phone_id = s.whatsapp_phone_number_id
        self.http = httpx.Client(headers={"Authorization": f"Bearer {s.whatsapp_token}"},
                                 timeout=20, follow_redirects=False, transport=transport)

    def _send(self, to: str, payload: dict) -> dict:
        body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, **payload}
        r = self.http.post(f"{self.base}/{self.phone_id}/messages", json=body)
        if r.status_code >= 400:
            log.error("WhatsApp send failed %s: %s", r.status_code, r.text[:300])
        r.raise_for_status()
        return r.json()

    def send_text(self, to: str, text: str) -> dict:
        return self._send(to, {"type": "text", "text": {"body": text[:4096], "preview_url": False}})

    def send_buttons(self, to: str, body: str, buttons: list[tuple[str, str]]) -> dict:
        """Up to 3 reply buttons; titles max 20 chars."""
        return self._send(to, {"type": "interactive", "interactive": {
            "type": "button",
            "body": {"text": body[:1024]},
            "action": {"buttons": [{"type": "reply", "reply": {"id": i, "title": t[:20]}} for i, t in buttons[:3]]},
        }})

    def send_list(self, to: str, body: str, button_label: str, rows: list[tuple[str, str, str]]) -> dict:
        """Up to 10 rows; row titles max 24 chars, descriptions max 72."""
        return self._send(to, {"type": "interactive", "interactive": {
            "type": "list",
            "body": {"text": body[:1024]},
            "action": {"button": button_label[:20], "sections": [{"title": "Options", "rows": [
                {"id": i, "title": t[:24], "description": d[:72]} for i, t, d in rows[:10]]}]},
        }})

    def send_template(self, to: str, name: str, lang: str = "en", params: list[str] | None = None) -> dict:
        comp = [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}] if params else []
        return self._send(to, {"type": "template", "template": {
            "name": name, "language": {"code": lang}, "components": comp}})

    def download_media(self, media_id: str) -> tuple[bytes, str]:
        if not _MEDIA_ID.fullmatch(media_id or ""):
            raise MediaError("invalid media id")
        try:
            meta = self.http.get(f"{self.base}/{media_id}")
            meta.raise_for_status()
            info = meta.json()
        except (httpx.HTTPError, ValueError) as e:
            raise MediaError(f"media lookup failed: {type(e).__name__}") from e

        mime = str(info.get("mime_type") or "").split(";")[0].strip().lower()
        if mime not in ALLOWED_MEDIA_MIME:
            raise MediaError(f"unsupported media type {mime!r}")
        try:
            size = int(info.get("file_size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size > MAX_MEDIA_BYTES:
            raise MediaError("media too large")
        try:
            url = httpx.URL(str(info.get("url") or ""))
        except httpx.InvalidURL as e:
            raise MediaError("invalid media url") from e
        host = (url.host or "").lower()
        if url.scheme != "https" or not host.endswith(_MEDIA_HOST_SUFFIXES):
            raise MediaError("media url is not on a Meta host")  # never send our token elsewhere

        data = bytearray()
        try:
            with self.http.stream("GET", url, timeout=60) as r:
                r.raise_for_status()
                for chunk in r.iter_bytes():
                    data += chunk
                    if len(data) > MAX_MEDIA_BYTES:
                        raise MediaError("media too large")
        except httpx.HTTPError as e:
            raise MediaError(f"media download failed: {type(e).__name__}") from e

        actual = _sniff_image(bytes(data[:16]))
        if actual is None:
            raise MediaError("file is not a JPEG/PNG/WebP image")
        return bytes(data), actual


class FakeWhatsApp:
    """Records messages instead of sending them (tests + local simulator)."""

    def __init__(self, media: dict[str, tuple[bytes, str]] | None = None):
        self.outbox: list[dict] = []
        self.media = media or {}

    def send_text(self, to, text):
        self.outbox.append({"to": to, "type": "text", "text": text})

    def send_buttons(self, to, body, buttons):
        self.outbox.append({"to": to, "type": "buttons", "text": body, "options": buttons})

    def send_list(self, to, body, button_label, rows):
        self.outbox.append({"to": to, "type": "list", "text": body, "options": [(i, t) for i, t, _ in rows]})

    def send_template(self, to, name, lang="en", params=None):
        self.outbox.append({"to": to, "type": "template", "name": name, "params": params})

    def download_media(self, media_id):
        if media_id not in self.media:
            raise MediaError("unknown media id")
        return self.media[media_id]
