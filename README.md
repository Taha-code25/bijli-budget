# Bijli Budget

A WhatsApp assistant that helps Karachi households keep their monthly K-Electric (KE) consumption
under a unit limit, so their electricity bill doesn't jump.

## The problem

Households in Karachi that use 200 units or less a month are billed as *protected* consumers, at
much lower rates. Crossing that line by even one unit can raise the month's bill sharply and remove
the protected status for months afterwards. Most families only find out they crossed it when the
bill arrives, when it's too late to change anything.

Bijli Budget turns the limit into a daily plan people can act on: how many hours of AC they can run
today and still stay under it.

## How it works

1. **Bill photo.** The user sends a photo of their KE bill on WhatsApp. A vision language model
   reads the units billed, tariff, amount and the 13-month usage history table.
2. **Five one-tap questions** about the home: number of ACs, inverter or not, tonnage, fridges,
   water motor and electric heater.
3. **Personal forecast.** A per-household model predicts this billing month's consumption and
   converts the remaining budget into hours of AC per day, plus the saving tips worth the most units
   for that particular home.
4. **Daily loop.** Every evening the user gets a one-tap check-in ("How long did the AC run
   today?"); every morning they get where they stand and today's budget. Both are scheduled with n8n.
5. **Self-correction.** Each new bill scores the previous forecast (MAPE) and recalibrates the
   household's model.

## Architecture

```
WhatsApp user --> Meta Cloud API --> FastAPI /webhook --> Bot (state machine)
                                          |                 |-- bill_ocr     (vision LLM: Gemini / OpenAI / Claude)
n8n (08:00 / 21:00 PKT) --> /jobs/* ------+                 |-- forecasting  (base load + k * CDD regression)
                                                            |-- budget       (daily allowance -> AC hours)
Open-Meteo --> weather.py (cooling degree days)             +-- PostgreSQL
```

## Forecasting model

Each household is modelled as

```
units(period) = base_kwh_per_day * days  +  k * CDD(period)
```

- **CDD** (cooling degree days) is the sum of max(0, daily mean temperature - 24 C). Karachi
  climatology is built in, and the next 16 days come from the Open-Meteo forecast.
- With at least 4 months of history and a real summer/winter spread, `base` and `k` are fitted by
  least squares. With less history, `k` comes from the appliance survey and only `base` is fitted.
  With no history, the model is appliance-based.
- Days with a check-in use the reported usage; other days use the model's expectation.
- When a new bill arrives, the forecast for the closed cycle is scored, the base load is refitted,
  and a calibration factor corrects how far the check-in estimates were off.

Planned improvements: a gradient-boosted model pooled across households (lags, humidity, Ramadan,
load-shedding hours), clustering households for better cold starts, and an optional hardware tier
using an ESP32 with a current-clamp sensor.

## Security and privacy

The service handles personal data (phone numbers and household consumption) and accepts files from
strangers, so it is built defensively. Every item below is covered by automated tests.

| Threat | Protection |
|---|---|
| Forged webhook requests | HMAC-SHA256 signature verification with constant-time comparison |
| Messages meant for another number | Only events for the service's own WhatsApp phone number ID are processed |
| Malformed or oversized payloads | 256 KB streamed size cap; every field is type-checked and junk is dropped |
| Database leak | Phone numbers encrypted at rest (Fernet) and looked up through an HMAC blind index; names, bill photos and full account numbers are never stored |
| Malicious files | Media downloaded only over HTTPS from Meta hosts, image types only, 10 MB cap, file signature checked |
| Prompt injection through the bill image | Model output treated as untrusted input: whitelisted fields, type and range checks, length caps |
| Abuse and cost attacks | Per-number message limits, per-user bill-photo limits and a global daily OCR cap |
| Unauthorised API access | Token-protected job endpoints; users addressed by internal ID so phone numbers never appear in URLs or logs |
| Secrets in logs | API keys sent in headers; outbound request URLs not logged |
| Unsafe deployment | Production mode refuses to start with weak or missing secrets; container runs as non-root with a read-only filesystem |
| Right to erasure | A `delete` command removes the user and all of their data |

WhatsApp Cloud API messages are decrypted by Meta for delivery, and bill photos are processed by the
OCR provider, so the service is not end-to-end encrypted; this is stated to users in the welcome
message.

## Tech stack

- **Backend:** Python, FastAPI, SQLAlchemy, PostgreSQL (SQLite for development)
- **Messaging:** WhatsApp Cloud API (Meta)
- **Bill reading:** Google Gemini vision (OpenAI and Anthropic supported as alternatives)
- **Scheduling:** n8n
- **Weather:** Open-Meteo
- **Security:** cryptography (Fernet), HMAC signatures, rate limiting
- **Deployment:** Docker, Docker Compose
- **Testing:** pytest (37 tests covering tariffs, the model, budgeting, the full WhatsApp flow and security)

## Project structure

```
app/
  main.py         API routes: webhook, scheduled jobs, read endpoints
  bot.py          conversation state machine
  messages.py     all user-facing text
  bill_ocr.py     vision-model bill reader and output validation
  forecasting.py  household model, fitting, calibration, threshold choice
  budget.py       cycle status, daily allowance to AC hours, ranked tips
  appliances.py   typical appliance consumption
  weather.py      cooling degree days: climatology and live forecast
  tariff.py       cost estimates from data/tariff.json
  services.py     database operations
  whatsapp.py     WhatsApp client, webhook parsing, safe media download
  crypto.py       encryption at rest and blind index
  ratelimit.py    abuse limits
  models.py, db.py, config.py
scripts/simulate_chat.py   chat with the bot in a terminal, no WhatsApp needed
tests/
n8n/daily_jobs.json        scheduled workflow
```

## Status

Working prototype, tested end to end on WhatsApp with real KE bills. Next steps are a pilot with
Karachi households to measure forecast accuracy over full billing cycles, Urdu and Roman Urdu
support, and WhatsApp message templates for users who haven't replied in the last 24 hours.
