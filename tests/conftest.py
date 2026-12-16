import base64
import os
from datetime import date

# Isolated test DB, no network, and fixed test values for every security setting, so tests never
# depend on (or read secrets from) the developer's real .env.
os.environ.update({
    "APP_ENV": "development",
    "DATABASE_URL": "sqlite:///./test_bijli.db",
    "USE_LIVE_WEATHER": "false",
    "WHATSAPP_APP_SECRET": "",
    "WHATSAPP_PHONE_NUMBER_ID": "",
    "WHATSAPP_TOKEN": "test-wa-token",
    "JOB_TOKEN": "test-token",
    "WHATSAPP_VERIFY_TOKEN": "change-me",
    "DATA_KEY": base64.urlsafe_b64encode(b"k" * 32).decode(),
    "INDEX_KEY": "test-index-key-test-index-key-0123456789",
    "OCR_PROVIDER": "gemini",
    "GEMINI_API_KEY": "",
    "OPENAI_API_KEY": "",
    "ANTHROPIC_API_KEY": "",
})

import pytest  # noqa: E402

from app.db import Base, SessionLocal, engine  # noqa: E402
from app import models  # noqa: E402,F401
from app.ratelimit import limiter  # noqa: E402


@pytest.fixture()
def db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    limiter.reset()
    s = SessionLocal()
    yield s
    s.close()


def sample_ocr(units=140, present=date(2026, 12, 4), previous=date(2026, 11, 4), protected=True):
    """What the vision model returns (after normalize) for a typical protected flat."""
    return {
        "is_electricity_bill": True,
        "account_last4": "5678",
        "tariff": "A-1R",
        "protected": protected,
        "reading_date_previous": previous,
        "reading_date_present": present,
        "previous_reading": 10000,
        "present_reading": 10000 + units,
        "units_billed": units,
        "amount_payable": 3100,
        "bill_month": "2026-12",
        "history": [
            {"month": "2026-01", "units": 120}, {"month": "2026-02", "units": 115},
            {"month": "2026-03", "units": 130}, {"month": "2026-04", "units": 150},
            {"month": "2026-05", "units": 175}, {"month": "2026-06", "units": 196},
            {"month": "2026-07", "units": 199}, {"month": "2026-08", "units": 194},
            {"month": "2026-09", "units": 188}, {"month": "2026-10", "units": 185},
            {"month": "2026-11", "units": 165}, {"month": "2026-12", "units": units},
        ],
        "warnings": [],
        "raw": {},
    }
