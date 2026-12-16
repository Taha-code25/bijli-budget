"""FastAPI app: WhatsApp webhook + job endpoints for n8n."""
import hmac
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.bill_ocr import extract_bill
from app.bot import Bot
from app.config import get_settings
from app.crypto import blind_index, decrypt, encrypt
from app.db import SessionLocal, get_db, init_db
from app.models import ProcessedMessage, User
from app.ratelimit import limiter
from app.services import accuracy_report, onboarded_users, status_for
from app.weather import fetch_forecast_temps
from app.whatsapp import WhatsAppClient, parse_webhook, verify_signature

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bijli")
logging.getLogger("httpx").setLevel(logging.WARNING)  # don't log every outbound request URL
PKT = ZoneInfo("Asia/Karachi")


def check_security_config() -> None:
    """Refuse to run in production with unsafe settings; warn about them in development."""
    s = get_settings()
    # Fail fast on missing/invalid encryption keys in every environment.
    if decrypt(encrypt("self-test")) != "self-test" or len(blind_index("0")) != 64:
        raise RuntimeError("encryption self-test failed")
    problems = s.security_problems()
    if s.is_production and problems:
        raise RuntimeError("Refusing to start in production:\n- " + "\n- ".join(problems))
    for p in problems:
        log.warning("INSECURE (ok for development only): %s", p)


@asynccontextmanager
async def lifespan(app: FastAPI):
    check_security_config()
    init_db()
    yield


_prod = get_settings().is_production
app = FastAPI(title="Bijli Budget", version="0.1.0", lifespan=lifespan,
              # Don't publish an API map to the internet in production.
              docs_url=None if _prod else "/docs", redoc_url=None,
              openapi_url=None if _prod else "/openapi.json")


@lru_cache
def _shared_whatsapp_client() -> WhatsAppClient:
    return WhatsAppClient()  # one connection pool for the whole process


# Swappable in tests / the local simulator.
app.state.wa_factory = _shared_whatsapp_client
app.state.ocr_fn = extract_bill
app.state.now_fn = lambda: datetime.now(PKT).replace(tzinfo=None)

_forecast_cache: dict = {"at": 0.0, "data": {}}


def get_forecast() -> dict:
    if time.time() - _forecast_cache["at"] > 3 * 3600:
        _forecast_cache["data"] = fetch_forecast_temps()
        _forecast_cache["at"] = time.time()
    return _forecast_cache["data"]


def make_bot(db: Session) -> Bot:
    return Bot(db, app.state.wa_factory(), app.state.ocr_fn, get_forecast(), app.state.now_fn())


def _same_secret(given: str, expected: str) -> bool:
    """Constant-time comparison, so response timing can't reveal how much of a guess was right."""
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


def require_job_token(x_job_token: str = Header(default="")):
    if not _same_secret(x_job_token, get_settings().job_token):
        raise HTTPException(status_code=401, detail="bad job token")


@app.get("/health")
def health():
    return {"ok": True}


# ---------------- WhatsApp webhook ----------------
@app.get("/webhook", response_class=PlainTextResponse)
def verify_webhook(mode: str = Query(alias="hub.mode", default=""),
                   token: str = Query(alias="hub.verify_token", default=""),
                   challenge: str = Query(alias="hub.challenge", default="")):
    if (mode == "subscribe" and _same_secret(token, get_settings().whatsapp_verify_token)
            and re.fullmatch(r"[A-Za-z0-9_\-]{1,128}", challenge)):
        return challenge
    raise HTTPException(status_code=403, detail="verification failed")


def _process(messages) -> None:
    s = get_settings()
    db = SessionLocal()
    try:
        bot = make_bot(db)
        for m in messages:
            if not limiter.allow(("msg", m.wa_id), s.max_messages_per_minute, 60):
                log.warning("rate limit: dropped message %s", m.message_id)
                continue  # no reply: replying to a flood would cost us money too
            try:
                db.add(ProcessedMessage(wa_message_id=m.message_id))
                db.commit()
            except IntegrityError:
                db.rollback()
                continue  # duplicate delivery from Meta
            try:
                bot.handle(m)
            except Exception:
                log.exception("failed handling message %s", m.message_id)
                db.rollback()
    finally:
        db.close()


@app.post("/webhook")
async def receive_webhook(request: Request, background: BackgroundTasks):
    limit = get_settings().max_webhook_bytes
    declared = request.headers.get("content-length")
    if declared and (not declared.isdigit() or int(declared) > limit):
        raise HTTPException(status_code=413, detail="payload too large")
    raw = bytearray()
    async for chunk in request.stream():  # also enforces the limit when no length is declared
        raw += chunk
        if len(raw) > limit:
            raise HTTPException(status_code=413, detail="payload too large")
    raw = bytes(raw)
    if not verify_signature(raw, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=401, detail="bad signature")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid json")
    messages = parse_webhook(payload)
    if messages:
        background.add_task(_process, messages)  # reply 200 fast; Meta retries slow webhooks
    return {"received": len(messages)}


# ---------------- Jobs (call from n8n Schedule triggers) ----------------
def _for_each_user(db: Session, fn_name: str) -> dict:
    bot = make_bot(db)
    sent, failed = 0, 0
    for user in onboarded_users(db):
        try:
            getattr(bot, fn_name)(user)
            sent += 1
        except Exception:
            log.exception("%s failed for user %s", fn_name, user.id)
            failed += 1
    return {"sent": sent, "failed": failed}


@app.post("/jobs/morning-update", dependencies=[Depends(require_job_token)])
def job_morning(db: Session = Depends(get_db)):
    """Run ~8am PKT: today's status + budget for every active user."""
    return _for_each_user(db, "send_status")


@app.post("/jobs/evening-checkin", dependencies=[Depends(require_job_token)])
def job_evening(db: Session = Depends(get_db)):
    """Run ~9pm PKT: 1-tap usage check-in for every active user."""
    return _for_each_user(db, "send_checkin")


# ---------------- Read APIs (dashboards, n8n, debugging) ----------------
# Addressed by internal user id, not phone number: URLs end up in access logs and proxies.
@app.get("/users/{user_id}/status", dependencies=[Depends(require_job_token)])
def user_status(user_id: int, db: Session = Depends(get_db)):
    user = db.get(User, user_id)
    if not user or user.state != "active":
        raise HTTPException(status_code=404, detail="user not onboarded")
    st, model = status_for(db, user, app.state.now_fn().date(), get_forecast())
    return {"status": asdict(st), "model": asdict(model)}


@app.get("/metrics/accuracy", dependencies=[Depends(require_job_token)])
def metrics_accuracy(db: Session = Depends(get_db)):
    return accuracy_report(db)
