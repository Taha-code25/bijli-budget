"""Each test here proves one security property; if one fails, that protection is broken."""
import hashlib
import hmac
import json
import sqlite3

import httpx
import pytest
from sqlalchemy import func, select

from app import bill_ocr, whatsapp
from app.config import get_settings
from app.crypto import blind_index
from app.main import check_security_config
from app.models import Bill, CheckIn, MonthlyUsage, Prediction, User
from app.whatsapp import MediaError, WhatsAppClient
from tests.test_bot_flow import WA, env, send, user, webhook  # noqa: F401  (env is a fixture)

JOB = {"X-Job-Token": "test-token"}


def onboard(c):
    send(c, "text", "Hi")
    send(c, "image", "img1")
    for kind, val in [("list", "acn_1"), ("button", "act_non"), ("button", "ton_15"),
                      ("button", "fr_1"), ("button", "mo_y"), ("button", "he_n")]:
        send(c, kind, val)


def count(db, model):
    db.expire_all()
    return db.scalar(select(func.count()).select_from(model))


# ---------- personal data at rest ----------
def test_phone_number_is_encrypted_and_name_not_stored(env):
    c, fake, db, _ = env
    send(c, "text", "Hi")
    assert "Taha" in fake.outbox[-1]["text"]  # greeting still personal...
    raw = sqlite3.connect("test_bijli.db")
    cols = [r[1] for r in raw.execute("PRAGMA table_info(users)")]
    assert "name" not in cols                 # ...but the name is never written down
    stored_id, stored_hash = raw.execute("SELECT wa_id, wa_id_hash FROM users").fetchone()
    dump = "\n".join(raw.iterdump())
    raw.close()
    assert WA not in dump and "Taha" not in dump  # not anywhere in the database
    assert stored_id != WA and stored_hash == blind_index(WA)
    assert user(db).wa_id == WA               # the app still reads it transparently


def test_bill_audit_data_has_no_free_text(env, monkeypatch):
    raw = {"is_electricity_bill": True, "account_number": "0400099990000", "units_billed": 198,
           "notes": "Customer Sample Person, House 12 Block X Sample Town",
           "tariff": "A-1R", "bill_month": "2023-05", "history": []}
    monkeypatch.setitem(bill_ocr._PROVIDERS, "gemini", lambda img, mime: dict(raw))
    out = bill_ocr.extract_bill(b"x")
    stored = json.dumps(out["raw"])
    assert "Sample Person" not in stored and "0400099990000" not in stored and "notes" not in out["raw"]
    assert out["account_last4"] == "0000"


# ---------- untrusted model output ----------
def test_model_output_is_validated():
    out = bill_ocr.normalize({
        "is_electricity_bill": "maybe", "tariff": "A" * 500, "protected": "yes",
        "units_billed": "999999999", "amount_payable": -5, "bill_month": "2023-13",
        "reading_date_present": "1999-01-01", "previous_reading": True,
        "history": [{"month": "2023-01", "units": 100}, "junk", {"month": "x", "units": 1}] * 50,
    })
    assert len(out["tariff"]) <= 32
    assert out["protected"] is None and out["units_billed"] is None and out["amount_payable"] is None
    assert out["bill_month"] is None and out["reading_date_present"] is None
    assert out["previous_reading"] is None
    assert len(out["history"]) <= bill_ocr.MAX_HISTORY
    with pytest.raises(bill_ocr.OCRError):
        bill_ocr.normalize(["not", "an", "object"])


def test_garbled_model_response_becomes_ocr_error(monkeypatch):
    def broken(img, mime):
        return {}["candidates"]  # what a blocked/empty Gemini response looks like
    monkeypatch.setitem(bill_ocr._PROVIDERS, "gemini", broken)
    with pytest.raises(bill_ocr.OCRError):
        bill_ocr.extract_bill(b"x")


# ---------- webhook authenticity ----------
def _signed_post(c, body: bytes, secret: str | None):
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return c.post("/webhook", content=body, headers=headers)


def test_webhook_requires_valid_signature(env, monkeypatch):
    c, fake, _, _ = env
    monkeypatch.setattr(get_settings(), "whatsapp_app_secret", "app-secret")
    body = json.dumps(webhook("text", "Hi", "wamid.sig")).encode()
    assert _signed_post(c, body, None).status_code == 401
    assert _signed_post(c, body, "wrong-secret").status_code == 401
    assert fake.outbox == []
    assert _signed_post(c, body, "app-secret").status_code == 200
    assert fake.outbox  # only the correctly signed request was handled


def test_production_never_skips_signature_check(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "whatsapp_app_secret", "")
    monkeypatch.setattr(s, "app_env", "production")
    assert whatsapp.verify_signature(b"{}", None) is False


def test_messages_for_another_phone_number_are_ignored(env, monkeypatch):
    c, fake, _, _ = env
    monkeypatch.setattr(get_settings(), "whatsapp_phone_number_id", "111")
    payload = webhook("text", "Hi", "wamid.x")
    payload["entry"][0]["changes"][0]["value"]["metadata"] = {"phone_number_id": "999"}
    assert c.post("/webhook", json=payload).json() == {"received": 0}
    payload["entry"][0]["changes"][0]["value"]["metadata"] = {"phone_number_id": "111"}
    assert c.post("/webhook", json=payload).json() == {"received": 1}


def test_oversized_and_malformed_payloads(env):
    c, _, _, _ = env
    big = b'{"x":"' + b"a" * (get_settings().max_webhook_bytes + 10) + b'"}'
    assert c.post("/webhook", content=big, headers={"Content-Type": "application/json"}).status_code == 413
    assert c.post("/webhook", content=b"{not json", headers={"Content-Type": "application/json"}).status_code == 400
    for junk in ({"entry": "x"}, {"entry": [{"changes": [{"value": {"messages": [{"from": "abc"}]}}]}]}, []):
        assert c.post("/webhook", json=junk).json() == {"received": 0}


def test_webhook_verification_rejects_odd_challenge(env):
    c, _, _, _ = env
    r = c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "change-me",
                                  "hub.challenge": "<script>alert(1)</script>"})
    assert r.status_code == 403


# ---------- job / read API auth ----------
def test_job_endpoints_require_token(env, monkeypatch):
    c, _, _, _ = env
    assert c.post("/jobs/morning-update").status_code == 401
    assert c.post("/jobs/morning-update", headers={"X-Job-Token": "test-token-x"}).status_code == 401
    assert c.post("/jobs/morning-update", headers=JOB).status_code == 200
    monkeypatch.setattr(get_settings(), "job_token", "")  # unset token must lock, not open, the API
    assert c.post("/jobs/morning-update", headers={"X-Job-Token": ""}).status_code == 401


def test_read_api_does_not_take_phone_numbers(env):
    c, _, _, _ = env
    assert c.get(f"/users/{WA}x/status", headers=JOB).status_code == 422


# ---------- right to erasure ----------
def test_delete_erases_everything(env):
    c, fake, db, _ = env
    onboard(c)
    send(c, "list", "ac_5")
    assert count(db, Prediction) and count(db, Bill) and count(db, MonthlyUsage) and count(db, CheckIn)

    send(c, "text", "delete")
    assert fake.outbox[-1]["type"] == "buttons"
    send(c, "button", "del_no")
    assert count(db, User) == 1

    send(c, "text", "DELETE")
    send(c, "button", "del_yes")
    assert "deleted" in fake.outbox[-1]["text"]
    for model in (User, Bill, MonthlyUsage, CheckIn, Prediction):
        assert count(db, model) == 0, model.__name__


def test_delete_from_unknown_number_creates_nothing(env):
    c, fake, db, _ = env
    send(c, "text", "delete")
    assert "nothing to delete" in fake.outbox[-1]["text"] and count(db, User) == 0


# ---------- abuse limits ----------
def test_bill_photo_limit(env, monkeypatch):
    c, fake, _, _ = env
    monkeypatch.setattr(get_settings(), "max_bill_photos_per_day", 2)
    calls = []
    from app.main import app
    real = app.state.ocr_fn
    app.state.ocr_fn = lambda image, mime: calls.append(1) or real(image, mime)
    send(c, "text", "Hi")
    for _ in range(3):
        send(c, "image", "img1")
    assert len(calls) == 2 and "try again tomorrow" in fake.outbox[-1]["text"]


def test_message_flood_is_dropped(env, monkeypatch):
    c, fake, _, _ = env
    monkeypatch.setattr(get_settings(), "max_messages_per_minute", 3)
    for _ in range(6):
        send(c, "text", "hello")
    assert len(fake.outbox) == 3


# ---------- media download ----------
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 100
GOOD_URL = "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1"


def _client(info: dict, content: bytes = JPEG):
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.url.host, req.headers.get("authorization")))
        if req.url.host == "graph.facebook.com":
            return httpx.Response(200, json=info)
        return httpx.Response(200, content=content)
    return WhatsAppClient(transport=httpx.MockTransport(handler)), seen


def test_media_download_happy_path():
    wa, _ = _client({"url": GOOD_URL, "mime_type": "image/jpeg", "file_size": len(JPEG)})
    assert wa.download_media("123") == (JPEG, "image/jpeg")


@pytest.mark.parametrize("info,content", [
    ({"url": "https://evil.example.com/x", "mime_type": "image/jpeg"}, JPEG),     # token exfiltration
    ({"url": "http://lookaside.fbsbx.com/x", "mime_type": "image/jpeg"}, JPEG),   # not https
    ({"url": "https://fbsbx.com.evil.io/x", "mime_type": "image/jpeg"}, JPEG),    # look-alike host
    ({"url": GOOD_URL, "mime_type": "application/pdf"}, JPEG),                    # wrong type
    ({"url": GOOD_URL, "mime_type": "image/jpeg", "file_size": 50 * 1024 * 1024}, JPEG),  # too big
    ({"url": GOOD_URL, "mime_type": "image/jpeg"}, b"<html>not an image</html>"),  # lies about type
])
def test_media_download_rejects_unsafe(info, content):
    wa, seen = _client(info, content)
    with pytest.raises(MediaError):
        wa.download_media("123")
    assert all(host == "graph.facebook.com" or host.endswith(".fbsbx.com") for host, _ in seen)


def test_media_download_stops_at_size_limit(monkeypatch):
    monkeypatch.setattr(whatsapp, "MAX_MEDIA_BYTES", 50)
    wa, _ = _client({"url": GOOD_URL, "mime_type": "image/jpeg"})  # no file_size declared
    with pytest.raises(MediaError):
        wa.download_media("123")


def test_media_id_is_validated():
    wa, seen = _client({})
    with pytest.raises(MediaError):
        wa.download_media("../../me")
    assert seen == []


# ---------- configuration ----------
def test_production_refuses_unsafe_config(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "app_env", "production")
    with pytest.raises(RuntimeError, match="Refusing to start"):
        check_security_config()
    problems = " ".join(s.security_problems())
    for needle in ("JOB_TOKEN", "WHATSAPP_VERIFY_TOKEN", "WHATSAPP_APP_SECRET", "Postgres", "OCR_PROVIDER"):
        assert needle in problems
