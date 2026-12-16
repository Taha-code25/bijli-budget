from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.crypto import blind_index
from app.main import app
from app.models import CheckIn, Prediction, User
from app.whatsapp import FakeWhatsApp
from tests.conftest import sample_ocr

WA = "923001234567"


def webhook(kind, value, mid):
    if kind == "text":
        m = {"type": "text", "text": {"body": value}}
    elif kind == "image":
        m = {"type": "image", "image": {"id": value, "mime_type": "image/jpeg"}}
    elif kind == "button":
        m = {"type": "interactive", "interactive": {"type": "button_reply", "button_reply": {"id": value, "title": "x"}}}
    else:
        m = {"type": "interactive", "interactive": {"type": "list_reply", "list_reply": {"id": value, "title": "x"}}}
    m.update({"from": WA, "id": mid, "timestamp": "0"})
    return {"entry": [{"changes": [{"value": {
        "contacts": [{"wa_id": WA, "profile": {"name": "Taha Faisal"}}], "messages": [m]}}]}]}


@pytest.fixture()
def env(db):
    fake = FakeWhatsApp()
    bills = {"img1": sample_ocr(), "img2": sample_ocr(units=176, previous=date(2026, 12, 4), present=date(2027, 1, 4))}
    clock = {"now": datetime(2026, 12, 16, 13, 0)}
    app.state.wa_factory = lambda: fake
    app.state.ocr_fn = lambda image, mime: bills[image.decode()]
    fake.media = {k: (k.encode(), "image/jpeg") for k in bills}
    app.state.now_fn = lambda: clock["now"]
    with TestClient(app) as c:
        yield c, fake, db, clock


def send(c, kind, value, n=[0]):
    n[0] += 1
    r = c.post("/webhook", json=webhook(kind, value, f"wamid.{n[0]}"))
    assert r.status_code == 200


def user(db):
    db.expire_all()
    return db.scalar(select(User).where(User.wa_id_hash == blind_index(WA)))


def test_webhook_verification(env):
    c, *_ = env
    ok = c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "change-me", "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.text == "42"
    assert c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "no", "hub.challenge": "1"}).status_code == 403


def test_full_onboarding_checkin_and_jobs(env):
    c, fake, db, clock = env
    send(c, "text", "Hi")
    assert "Taha" in fake.outbox[-1]["text"] and user(db).state == "await_bill"

    send(c, "text", "what?")
    assert "photo" in fake.outbox[-1]["text"]

    send(c, "image", "img1")
    texts = [m["text"] for m in fake.outbox[-3:]]
    assert any("Bill read successfully" in t for t in texts)
    assert user(db).state == "q_ac_count" and user(db).cycle_start == date(2026, 12, 4)

    send(c, "text", "two")                       # unexpected -> re-ask
    assert fake.outbox[-1]["type"] == "list"
    for kind, val in [("list", "acn_1"), ("button", "act_non"), ("button", "ton_15"),
                      ("button", "fr_1"), ("button", "mo_y"), ("button", "he_n")]:
        send(c, kind, val)
    u = user(db)
    assert u.state == "active" and u.ac_count == 1 and u.threshold_units == 200
    plan = fake.outbox[-1]["text"]
    assert "Your plan" in plan and "hrs of AC" in plan and "Rs" in plan
    print("\n----- PLAN -----\n" + plan)

    # Evening check-in at 21:00, user replies "4–6 hours"
    clock["now"] = datetime(2026, 12, 16, 21, 0)
    r = c.post("/jobs/evening-checkin", headers={"X-Job-Token": "test-token"})
    assert r.json() == {"sent": 1, "failed": 0} and fake.outbox[-1]["type"] == "list"
    send(c, "list", "ac_5")
    ck = db.scalar(select(CheckIn))
    assert ck.day == date(2026, 12, 16) and ck.ac_hours == 5 and ck.est_units > 9
    assert "Noted" in fake.outbox[-1]["text"]

    # Reply after midnight counts for the previous day
    clock["now"] = datetime(2026, 12, 17, 1, 30)
    send(c, "list", "ac_2")
    db.expire_all()
    assert db.scalar(select(CheckIn).where(CheckIn.day == date(2026, 12, 16))).ac_hours == 2

    # Morning job
    clock["now"] = datetime(2026, 12, 17, 8, 0)
    r = c.post("/jobs/morning-update", headers={"X-Job-Token": "test-token"})
    assert r.json()["sent"] == 1
    morning = fake.outbox[-1]["text"]
    assert "Day 14" in morning and "Today's budget" in morning
    print("\n----- MORNING -----\n" + morning)

    assert c.post("/jobs/morning-update").status_code == 401
    js = c.get(f"/users/{user(db).id}/status", headers={"X-Job-Token": "test-token"}).json()
    assert js["status"]["threshold"] == 200

    # Commands
    send(c, "text", "help"); assert "Commands" in fake.outbox[-1]["text"]
    send(c, "text", "stop"); assert user(db).active is False
    assert c.post("/jobs/morning-update", headers={"X-Job-Token": "test-token"}).json()["sent"] == 0
    send(c, "text", "start"); assert user(db).active is True

    # Next month: new bill closes the cycle, prediction gets scored
    clock["now"] = datetime(2027, 1, 6, 12, 0)
    send(c, "image", "img2")
    db.expire_all()
    scored = db.scalar(select(Prediction).where(Prediction.actual_units.is_not(None)))
    assert scored is not None and scored.actual_units == 176
    assert any("New bill saved" in m["text"] for m in fake.outbox[-3:] if m["type"] == "text")
    acc = c.get("/metrics/accuracy", headers={"X-Job-Token": "test-token"}).json()
    assert acc["n"] == 1 and acc["mape"] is not None
    assert user(db).cycle_start == date(2027, 1, 4)


def test_duplicate_webhook_is_ignored(env):
    c, fake, db, _ = env
    payload = webhook("text", "Hi", "wamid.dup")
    c.post("/webhook", json=payload)
    n = len(fake.outbox)
    c.post("/webhook", json=payload)
    assert len(fake.outbox) == n
