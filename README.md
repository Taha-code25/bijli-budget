# Bijli Budget ⚡

A WhatsApp assistant that helps Karachi households keep their K-Electric units under a limit
(usually the 200-unit protected limit), so their bill doesn't jump.

**How it works**
1. The user sends a photo of their KE bill → a vision LLM reads units, reading dates, protected status
   and the monthly units-history table.
2. Five 1-tap questions about the home (ACs, inverter or not, tonnage, fridges, motor, heater).
3. A per-household model forecasts this billing month and turns the remaining budget into
   **hours of AC per day**, plus the saving tips worth the most units for that home.
4. Every evening (n8n, 9pm): a 1-tap check-in, "how long did the AC run today?".
   Every morning (n8n, 8am): where they stand and today's budget.
5. Each new bill scores the last forecast (MAPE) and recalibrates the household.

```
WhatsApp user ──► Meta Cloud API ──► FastAPI /webhook ──► Bot (state machine)
                                         │                   ├─ bill_ocr  (Gemini / OpenAI / Claude vision)
n8n (cron 8am / 9pm) ──► /jobs/*  ───────┘                   ├─ forecasting (base + k·CDD regression)
                                                             ├─ budget  (daily allowance → AC hours)
Open-Meteo (free) ──► weather.py (cooling degree days)       └─ Postgres / SQLite
```

## The data-science part

Each household is modelled as

```
units(period) = base_kwh_per_day × days  +  k × CDD(period)
```

- **CDD** (cooling degree days) = Σ max(0, daily mean temp − 24 °C). Karachi climatology is built in
  (`app/weather.py`); the next 16 days come live from Open-Meteo.
- With ≥ 4 months of bill history and a real summer/winter spread, `base` and `k` are fitted by least
  squares. With less history, `k` comes from the appliance survey and only `base` is fitted.
  With no history, it's appliance-only.
- Days with a check-in use the reported usage; days without one use the model's expectation.
- When a new bill arrives: the forecast for the closed cycle is scored (`/metrics/accuracy` gives
  MAPE), the base load is refitted, and `calibration_factor` corrects how far check-in estimates
  were off.

Ideas for the next iterations: LightGBM on pooled households (lags, humidity, Ramadan, load-shedding
hours), clustering households for cold start, and the ESP32 + CT-clamp sensor tier.

## Run it locally (no WhatsApp needed)

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows   (source .venv/bin/activate on Mac/Linux)
pip install -r requirements.txt
copy .env.example .env             # then fill in GEMINI_API_KEY (free key at aistudio.google.com)
python -m app.crypto >> .env       # adds DATA_KEY and INDEX_KEY (encryption at rest)

python -m pytest -q                # 37 tests: tariff, model, budget, WhatsApp flow, security
python -m scripts.simulate_chat --fake-ocr      # chat with the bot in your terminal
python -m scripts.simulate_chat                 # same, but "/photo my_bill.jpg" uses real OCR
```

## Connect real WhatsApp (Meta Cloud API)

1. developers.facebook.com → **Create app** → type *Business* → add the **WhatsApp** product.
2. *WhatsApp → API Setup*: copy the **temporary access token** and **Phone number ID** into `.env`.
   Add your own number as a test recipient. (For production, create a System User token that doesn't expire.)
3. *App settings → Basic*: copy the **App secret** into `WHATSAPP_APP_SECRET`.
4. Start the API and expose it:
   ```bash
   uvicorn app.main:app --reload --port 8000
   ngrok http 8000
   ```
5. *WhatsApp → Configuration → Webhook*: callback URL `https://<ngrok-id>.ngrok-free.app/webhook`,
   verify token = your `WHATSAPP_VERIFY_TOKEN`. Subscribe to the **messages** field.
6. Send "Hi" to the test number from your phone.

**24-hour rule:** WhatsApp only allows free-form messages within 24 h of the user's last message.
The 9pm check-in reply keeps the window open for the 8am update. Users who stop replying need an
approved *template* message (`WhatsAppClient.send_template`); create a "utility" template in
WhatsApp Manager when you go beyond testing.

## n8n schedules

1. In n8n: *Credentials → Add credential → Header Auth*. Name it `Bijli job token`,
   header name `X-Job-Token`, value = your `JOB_TOKEN`. (The token lives in n8n's encrypted
   credential store, not in the workflow, so exporting/sharing the workflow can't leak it.)
2. Import `n8n/daily_jobs.json`, open each HTTP node and confirm it uses that credential, then activate.
3. If n8n runs on your machine (not in Docker), change the URLs from `http://api:8000` to
   `http://localhost:8000`.

| Workflow node | Time (PKT) | Calls |
|---|---|---|
| Every day 8am | 08:00 | `POST /jobs/morning-update` |
| Every day 9pm | 21:00 | `POST /jobs/evening-checkin` |

## Run everything with Docker

```bash
docker compose up --build     # api 127.0.0.1:8000, postgres (internal only), n8n 127.0.0.1:5678
```

The API container runs with `APP_ENV=production`, so it **refuses to start** until `.env` has every
secret set and strong (it prints exactly what's missing). Put a TLS reverse proxy (e.g. Caddy) in
front of port 8000; don't expose n8n's editor publicly.

## API

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/webhook` | verify token | Meta webhook verification |
| POST | `/webhook` | X-Hub-Signature-256 | Incoming WhatsApp messages |
| POST | `/jobs/morning-update` | X-Job-Token | Status + budget to all active users |
| POST | `/jobs/evening-checkin` | X-Job-Token | 1-tap check-in to all active users |
| GET | `/users/{user_id}/status` | X-Job-Token | Cycle status + fitted model as JSON (by internal id, never phone number) |
| GET | `/metrics/accuracy` | X-Job-Token | Forecast MAPE across scored cycles |

## Project layout

```
app/
  main.py         FastAPI routes, webhook, jobs
  bot.py          conversation state machine
  messages.py     all user-facing text (translate here)
  bill_ocr.py     vision-LLM bill reader + validation
  forecasting.py  household model, fitting, calibration, threshold choice
  budget.py       cycle status, daily allowance → AC hours, ranked tips
  appliances.py   typical appliance consumption
  weather.py      CDD climatology + Open-Meteo forecast
  tariff.py       cost estimates from data/tariff.json
  services.py     DB operations
  whatsapp.py     Cloud API client, webhook parsing + validation, safe media download, fake client
  crypto.py       encryption at rest (phone numbers) + blind index
  ratelimit.py    per-number and global abuse limits
  models.py, db.py, config.py (incl. production security checks)
scripts/simulate_chat.py
tests/
n8n/daily_jobs.json
```

## Before real users

- **Check `app/data/tariff.json`.** Some unprotected slab rates are placeholders (marked `placeholder`), and
  the protected-category rules are under government review. The bot only quotes Rs amounts for the
  200-unit cliff; keep those numbers current.
- Appliance kWh values in `app/appliances.py` are typical figures; per-household calibration corrects them over time.

## Security

Every item below has a test in `tests/test_security.py`.

| Threat | Protection |
|---|---|
| Fake messages posted to `/webhook` | HMAC-SHA256 signature (`X-Hub-Signature-256`) checked with constant-time compare; production can't start without `WHATSAPP_APP_SECRET` |
| Messages meant for another WhatsApp number | Only events for our `WHATSAPP_PHONE_NUMBER_ID` are processed |
| Malformed / huge webhook bodies | 256 KB cap (streamed), every field type-checked; junk is dropped, never crashes |
| Database leak | Phone numbers encrypted (Fernet); lookups via HMAC blind index; WhatsApp names never stored; no bill photos stored; only last 4 account digits; raw model text never stored |
| Malicious "bill" files | Media fetched only over HTTPS from Meta hosts (token never sent elsewhere), JPEG/PNG/WebP only, ≤10 MB while streaming, magic bytes checked |
| Prompt injection via the bill photo | Model output treated as untrusted: whitelisted fields, type/range checks, length caps; nothing it returns is executed or echoed raw |
| Spam burning OCR quota / WhatsApp spend | Per-number message limit, per-user bill-photo limit, global daily OCR cap |
| Unauthorised job / data API calls | `X-Job-Token` (constant-time); an unset token locks the API; user API by internal id so phone numbers never appear in URLs or logs |
| Secrets leaking into logs | Gemini key sent as a header, outbound URL logging off, error messages carry no URLs |
| Weak production config | `APP_ENV=production` refuses to start with default/short tokens, SQLite, or missing keys |
| Container compromise | Non-root user, read-only filesystem, no-new-privileges; Postgres not reachable from outside; ports bound to localhost |
| Right to erasure | `delete` command (with confirmation) erases the user and all bills, history, check-ins and forecasts |

**What this does not (and cannot) cover:**
- *End-to-end encryption.* WhatsApp chats between people are end-to-end encrypted, but with the
  Cloud API, Meta decrypts messages on its servers to deliver them to this webhook. Bill photos are
  also sent to the OCR provider (Google Gemini by default). Say so in your privacy policy. On Gemini's
  **free tier** Google may use submitted content to improve its products; enable billing for real users.
- *Key loss.* If `DATA_KEY` is lost, stored phone numbers can't be decrypted. Back it up in a password manager.
- *A stolen server.* Anyone with both the database and `.env` can read everything. Keep `.env` readable
  only by the app, use full-disk / managed-DB encryption, and take encrypted backups.
- *Multiple API instances.* Rate limits are in memory; move them to Postgres/Redis if you scale out.
