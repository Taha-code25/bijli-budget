"""Read a K-Electric bill photo into structured JSON with a vision LLM.

Provider is chosen by OCR_PROVIDER (gemini | openai | anthropic). All three are called over
plain HTTPS with httpx, so there are no SDK dependencies.
"""
import base64
import json
import re
from datetime import date, datetime, timedelta

import httpx

from app.config import get_settings

PROMPT = """You are reading a photo of a K-Electric (Karachi, Pakistan) electricity bill.
Return ONLY a JSON object with these keys (use null when a value is not visible):

{
  "is_electricity_bill": true/false,
  "account_number": "13-digit account number as printed",
  "tariff": "tariff code/category text, e.g. A-1R",
  "protected": true/false/null  (true if the bill says Protected; false if Non-Protected/Unprotected),
  "sanctioned_load_kw": number,
  "reading_date_previous": "YYYY-MM-DD",
  "reading_date_present": "YYYY-MM-DD",
  "previous_reading": integer,
  "present_reading": integer,
  "units_billed": integer   (units consumed this bill),
  "amount_payable": number  (amount within due date, PKR),
  "due_date": "YYYY-MM-DD",
  "bill_month": "YYYY-MM"   (the billing month of this bill),
  "history": [ {"month": "YYYY-MM", "units": integer}, ... ]  (every month in the bill's consumption-history table),
  "notes": "anything unclear about the photo"
}
Dates on KE bills are usually day-month-year. Do not guess numbers you cannot read."""


class OCRError(Exception):
    pass


def _parse_json(text: str) -> dict:
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise OCRError("Model did not return JSON")
    return json.loads(m.group(0))


def _gemini(image: bytes, mime: str) -> dict:
    s = get_settings()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{s.gemini_model}:generateContent"
    body = {
        "contents": [{"parts": [
            {"text": PROMPT},
            {"inline_data": {"mime_type": mime, "data": base64.b64encode(image).decode()}},
        ]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0},
    }
    # Key goes in a header, not the URL: httpx logs request URLs, and errors include them.
    r = httpx.post(url, headers={"x-goog-api-key": s.gemini_api_key}, json=body, timeout=60)
    r.raise_for_status()
    return _parse_json(r.json()["candidates"][0]["content"]["parts"][0]["text"])


def _openai(image: bytes, mime: str) -> dict:
    s = get_settings()
    data_url = f"data:{mime};base64,{base64.b64encode(image).decode()}"
    body = {
        "model": s.openai_model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": PROMPT},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]}],
    }
    r = httpx.post("https://api.openai.com/v1/chat/completions", json=body, timeout=60,
                   headers={"Authorization": f"Bearer {s.openai_api_key}"})
    r.raise_for_status()
    return _parse_json(r.json()["choices"][0]["message"]["content"])


def _anthropic(image: bytes, mime: str) -> dict:
    s = get_settings()
    body = {
        "model": s.anthropic_model,
        "max_tokens": 1500,
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": mime,
                                         "data": base64.b64encode(image).decode()}},
            {"type": "text", "text": PROMPT},
        ]}],
    }
    r = httpx.post("https://api.anthropic.com/v1/messages", json=body, timeout=60, headers={
        "x-api-key": s.anthropic_api_key, "anthropic-version": "2023-06-01"})
    r.raise_for_status()
    return _parse_json(r.json()["content"][0]["text"])


_PROVIDERS = {"gemini": _gemini, "openai": _openai, "anthropic": _anthropic}


def _to_date(v) -> date | None:
    if not v:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d-%b-%y"):
        try:
            d = datetime.strptime(str(v)[:20], fmt).date()
        except ValueError:
            continue
        return d if date(2000, 1, 1) <= d <= date.today() + timedelta(days=60) else None
    return None


def _to_int(v, lo: int = 0, hi: int = 10**7) -> int | None:
    """Integer within [lo, hi], or None. Model output is untrusted, so out-of-range means unreadable."""
    if isinstance(v, bool):
        return None
    try:
        n = int(round(float(str(v).replace(",", "")[:20])))
    except (TypeError, ValueError, OverflowError):
        return None
    return n if lo <= n <= hi else None


def _to_bool(v) -> bool | None:
    return v if isinstance(v, bool) else None


def _to_str(v, max_len: int) -> str | None:
    if v is None or isinstance(v, (dict, list)):
        return None
    s = re.sub(r"[\x00-\x1f\x7f]", "", str(v)).strip()[:max_len]
    return s or None


def _to_month(v) -> str | None:
    s = str(v or "")
    return s if re.fullmatch(r"(19|20)\d{2}-(0[1-9]|1[0-2])", s) else None


MAX_HISTORY = 36


def normalize(raw: dict) -> dict:
    """Validate the model's JSON field by field. Adds `warnings` (list of str).

    The model reads text from a photo a stranger sent us, so its output is treated like user input:
    only known fields survive, every value is type- and range-checked, and nothing free-form is kept.
    """
    if not isinstance(raw, dict):
        raise OCRError("Model returned something other than a JSON object")
    warnings: list[str] = []
    out = {
        "is_electricity_bill": raw.get("is_electricity_bill") is not False,
        "account_last4": (re.sub(r"\D", "", str(raw.get("account_number") or "")[:40])[-4:] or None),
        "tariff": _to_str(raw.get("tariff"), 32),
        "protected": _to_bool(raw.get("protected")),
        "reading_date_previous": _to_date(raw.get("reading_date_previous")),
        "reading_date_present": _to_date(raw.get("reading_date_present")),
        "previous_reading": _to_int(raw.get("previous_reading")),
        "present_reading": _to_int(raw.get("present_reading")),
        "units_billed": _to_int(raw.get("units_billed"), 0, 20_000),
        "amount_payable": _to_int(raw.get("amount_payable"), 0, 5_000_000),
        "bill_month": _to_month(raw.get("bill_month")),
        "history": [],
    }
    history = raw.get("history") if isinstance(raw.get("history"), list) else []
    for h in history[:MAX_HISTORY]:
        if not isinstance(h, dict):
            continue
        m, u = _to_month(h.get("month")), _to_int(h.get("units"), 0, 20_000)
        if m and u is not None:
            out["history"].append({"month": m, "units": u})

    pr, cr, ub = out["previous_reading"], out["present_reading"], out["units_billed"]
    if pr is not None and cr is not None and ub is not None and cr - pr != ub:
        warnings.append(f"readings differ by {cr - pr} but units billed is {ub}")
    if ub is None and pr is not None and cr is not None and cr >= pr:
        out["units_billed"] = cr - pr
    if out["bill_month"] and out["units_billed"] is not None and not any(
            h["month"] == out["bill_month"] for h in out["history"]):
        out["history"].append({"month": out["bill_month"], "units": out["units_billed"]})
    if not out["reading_date_present"]:
        warnings.append("present reading date not found")
    if len(out["history"]) < 3:
        warnings.append("few history months found")
    out["warnings"] = warnings
    return out


def extract_bill(image: bytes, mime: str = "image/jpeg") -> dict:
    provider = get_settings().ocr_provider.lower()
    fn = _PROVIDERS.get(provider)
    if not fn:
        raise OCRError(f"Unknown OCR_PROVIDER '{provider}'")
    try:
        raw = fn(image, mime)
    except httpx.HTTPStatusError as e:
        raise OCRError(f"{provider} request failed: HTTP {e.response.status_code}") from e
    except httpx.HTTPError as e:
        raise OCRError(f"{provider} request failed: {type(e).__name__}") from e
    except (KeyError, IndexError, TypeError, ValueError) as e:  # blocked/empty/garbled response
        raise OCRError(f"{provider} returned an unexpected response: {type(e).__name__}") from e
    result = normalize(raw)
    # What we keep for debugging is the *validated* data, never the model's raw text: that could
    # contain the full account number, name, address or anything else it read off the photo.
    result["raw"] = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in result.items()
                     if k in _KEEP_FOR_AUDIT}
    return result


_KEEP_FOR_AUDIT = {"tariff", "protected", "reading_date_previous", "reading_date_present",
                   "previous_reading", "present_reading", "units_billed", "amount_payable",
                   "bill_month", "history", "warnings"}
