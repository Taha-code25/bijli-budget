"""Chat with the bot in your terminal, no WhatsApp needed.

    python -m scripts.simulate_chat              # uses your real OCR provider for photos
    python -m scripts.simulate_chat --fake-ocr   # uses a built-in sample bill

Type messages as the user. Special inputs:
    /photo path/to/bill.jpg   send a bill photo
    /tap <id>                 tap a button/list option (ids are shown in [brackets])
    /morning  /evening        run the daily jobs
    /quit
"""
import argparse
import mimetypes
import os
import sys
from datetime import datetime
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite:///./sim_bijli.db")

from app.bill_ocr import extract_bill  # noqa: E402
from app.bot import Bot  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.services import get_or_create_user  # noqa: E402
from app.weather import fetch_forecast_temps  # noqa: E402
from app.whatsapp import FakeWhatsApp, Incoming  # noqa: E402

WA_ID = "920000000000"


def sample_bill(_image, _mime):
    from tests.conftest import sample_ocr

    return sample_ocr()


def show(fake: FakeWhatsApp, start: int):
    for m in fake.outbox[start:]:
        print("\n🤖 " + m.get("text", f"[template {m.get('name')}]"))
        for opt in m.get("options", []):
            print(f"   [{opt[0]}] {opt[1]}")
    print()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fake-ocr", action="store_true")
    args = ap.parse_args()
    init_db()
    db = SessionLocal()
    fake = FakeWhatsApp()
    forecast = fetch_forecast_temps()
    ocr = sample_bill if args.fake_ocr else extract_bill
    n = 0
    print(__doc__)
    while True:
        try:
            line = input("👤 ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not line:
            continue
        n += 1
        start = len(fake.outbox)
        bot = Bot(db, fake, ocr, forecast, datetime.now())
        if line == "/quit":
            break
        if line.startswith("/photo"):
            path = Path(line.split(maxsplit=1)[1]) if len(line.split()) > 1 else Path("bill.jpg")
            data = path.read_bytes() if path.exists() else b"sample"
            mime = mimetypes.guess_type(str(path))[0] or "image/jpeg"
            fake.media[f"m{n}"] = (data, mime)
            msg = Incoming(WA_ID, f"sim{n}", "image", media_id=f"m{n}", mime=mime, name="Test")
        elif line.startswith("/tap"):
            msg = Incoming(WA_ID, f"sim{n}", "reply", text=line.split(maxsplit=1)[1])
        elif line in ("/morning", "/evening"):
            user = get_or_create_user(db, WA_ID)
            (bot.send_status if line == "/morning" else bot.send_checkin)(user)
            show(fake, start)
            continue
        else:
            msg = Incoming(WA_ID, f"sim{n}", "text", text=line, name="Test")
        bot.handle(msg)
        show(fake, start)


if __name__ == "__main__":
    sys.exit(main())
