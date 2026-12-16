"""Conversation state machine.

States: new → await_bill → q_ac_count → q_ac_type → q_ac_ton → q_fridge → q_motor → q_heater → active
"""
import logging
from datetime import date, datetime, timedelta
from typing import Callable

from sqlalchemy.orm import Session

from app import messages as M
from app.bill_ocr import OCRError, extract_bill
from app.budget import ranked_tips
from app.config import get_settings
from app.models import User
from app.ratelimit import limiter
from app.services import (
    delete_user_data,
    finalize_household,
    find_user,
    get_or_create_user,
    month_cdd_for,
    record_checkin,
    save_bill,
    status_for,
)
from app.whatsapp import Incoming, MediaError

log = logging.getLogger(__name__)

AC_ROWS = [("ac_0", "No AC today", ""), ("ac_2", "1–3 hours", ""), ("ac_5", "4–6 hours", ""),
           ("ac_8", "7–9 hours", ""), ("ac_11", "10+ hours", "")]
HEATER_ROWS = [("ht_0", "Didn't use it", ""), ("ht_1", "Under 1 hour", ""),
               ("ht_2", "1–3 hours", ""), ("ht_4", "More than 3 hours", "")]
GENERAL_BTNS = [("ck_less", "Less than usual"), ("ck_norm", "Normal"), ("ck_more", "More than usual")]
CHECKIN_SCALE = {"ck_less": 0.8, "ck_norm": 1.0, "ck_more": 1.25}


class Bot:
    def __init__(self, db: Session, wa, ocr_fn: Callable[[bytes, str], dict] = extract_bill,
                 forecast: dict | None = None, now: datetime | None = None):
        self.db, self.wa, self.ocr_fn, self.forecast = db, wa, ocr_fn, forecast or {}
        self.now = now or datetime.now()

    @property
    def today(self) -> date:
        return self.now.date()

    @property
    def checkin_day(self) -> date:
        # A reply after midnight but before 6am is about "yesterday".
        return self.today - timedelta(days=1) if self.now.hour < 6 else self.today

    # ---------- entry point ----------
    def handle(self, msg: Incoming) -> None:
        text = (msg.text or "").strip().lower()

        # Deleting must work from any state, and must not create a user just to delete it.
        if text in ("delete", "delete my data", "del_yes", "del_no"):
            existing = find_user(self.db, msg.wa_id)
            if text == "del_no":
                return self.wa.send_text(msg.wa_id, M.DELETE_CANCELLED)
            if not existing:
                return self.wa.send_text(msg.wa_id, M.NOTHING_TO_DELETE)
            if text == "del_yes":
                delete_user_data(self.db, existing)
                log.info("user %s deleted their data", existing.id)
                return self.wa.send_text(msg.wa_id, M.DELETED)
            return self.wa.send_buttons(msg.wa_id, M.CONFIRM_DELETE,
                                        [("del_yes", "Yes, delete all"), ("del_no", "Cancel")])

        user = get_or_create_user(self.db, msg.wa_id)

        if text in ("stop", "unsubscribe"):
            user.active = False
            self.db.commit()
            return self.wa.send_text(user.wa_id, M.STOPPED)
        if text == "start" and not user.active:
            user.active = True
            self.db.commit()
            return self.wa.send_text(user.wa_id, M.STARTED)
        if text == "reset" and user.state == "active":
            user.state = "q_ac_count"
            self.db.commit()
            return self.ask(user)

        if msg.kind == "image":
            return self.on_bill_image(user, msg)
        if msg.kind == "other":
            return self.wa.send_text(user.wa_id, M.PDF_NOT_SUPPORTED if user.state == "await_bill" else M.UNKNOWN)

        handler = getattr(self, f"st_{user.state}", None)
        return handler(user, msg, text) if handler else self.st_new(user, msg, text)

    # ---------- onboarding ----------
    def st_new(self, user: User, msg: Incoming, text: str):
        user.state = "await_bill"
        self.db.commit()
        name = f" {msg.name}" if msg.name else ""  # already sanitised; never stored
        self.wa.send_text(user.wa_id, M.WELCOME.format(name=name))

    def st_await_bill(self, user: User, msg: Incoming, text: str):
        self.wa.send_text(user.wa_id, M.ASK_BILL_AGAIN)

    def on_bill_image(self, user: User, msg: Incoming):
        s = get_settings()
        if not limiter.allow(("bill", user.id), s.max_bill_photos_per_day, 86_400):
            return self.wa.send_text(user.wa_id, M.TOO_MANY_BILLS)
        if not limiter.allow("ocr:global", s.max_ocr_calls_per_day, 86_400):
            log.error("daily OCR cap reached (%s); bill photos are paused", s.max_ocr_calls_per_day)
            return self.wa.send_text(user.wa_id, M.SERVICE_BUSY)
        self.wa.send_text(user.wa_id, M.READING_BILL)
        try:
            image, mime = self.wa.download_media(msg.media_id)
        except MediaError as e:
            log.warning("media rejected for user %s: %s", user.id, e)
            return self.wa.send_text(user.wa_id, M.BAD_IMAGE)
        try:
            ocr = self.ocr_fn(image, mime)  # the sniffed type, not what the sender claimed
        except OCRError as e:
            log.warning("OCR failed for user %s: %s", user.id, e)
            return self.wa.send_text(user.wa_id, M.OCR_FAILED)
        if not ocr.get("is_electricity_bill", True):
            return self.wa.send_text(user.wa_id, M.NOT_A_BILL)
        if ocr.get("units_billed") is None and not ocr.get("history"):
            return self.wa.send_text(user.wa_id, M.OCR_FAILED)

        was_active = user.state == "active"
        save_bill(self.db, user, ocr, today=self.today)
        if was_active:
            from app.models import Prediction
            from sqlalchemy import select

            scored = self.db.scalar(select(Prediction).where(
                Prediction.user_id == user.id, Prediction.actual_units.is_not(None))
                .order_by(Prediction.id.desc()))
            finalize_household(self.db, user, self.forecast, today=self.today)
            self.wa.send_text(user.wa_id, M.new_bill_message(
                ocr.get("units_billed"), scored.predicted_units if scored else None))
            return self.send_plan(user)

        self.wa.send_text(user.wa_id, M.bill_summary(ocr))
        user.state = "q_ac_count"
        self.db.commit()
        self.ask(user)

    def ask(self, user: User):
        to, s = user.wa_id, user.state
        if s == "q_ac_count":
            self.wa.send_list(to, M.Q_AC_COUNT, "Choose", [
                ("acn_0", "No AC", ""), ("acn_1", "1 AC", ""), ("acn_2", "2 ACs", ""), ("acn_3", "3 or more", "")])
        elif s == "q_ac_type":
            self.wa.send_buttons(to, M.Q_AC_TYPE, [("act_inv", "Inverter"), ("act_non", "Non-inverter"),
                                                   ("act_non_u", "Not sure")])
        elif s == "q_ac_ton":
            self.wa.send_buttons(to, M.Q_AC_TON, [("ton_1", "1 ton"), ("ton_15", "1.5 ton"), ("ton_2", "2 ton")])
        elif s == "q_fridge":
            self.wa.send_buttons(to, M.Q_FRIDGE, [("fr_0", "None"), ("fr_1", "1"), ("fr_2", "2 or more")])
        elif s == "q_motor":
            self.wa.send_buttons(to, M.Q_MOTOR, [("mo_y", "Yes"), ("mo_n", "No")])
        elif s == "q_heater":
            self.wa.send_buttons(to, M.Q_HEATER, [("he_y", "Yes"), ("he_n", "No")])

    def _answer(self, user: User, text: str, prefix: str) -> str | None:
        if text.startswith(prefix):
            return text[len(prefix):]
        self.ask(user)  # re-ask on anything unexpected
        return None

    def st_q_ac_count(self, user, msg, text):
        v = self._answer(user, text, "acn_")
        if v is None:
            return
        user.ac_count = int(v)
        user.state = "q_ac_type" if user.ac_count else "q_fridge"
        self.db.commit()
        self.ask(user)

    def st_q_ac_type(self, user, msg, text):
        v = self._answer(user, text, "act_")
        if v is None:
            return
        user.ac_inverter = v == "inv"  # "not sure" -> assume non-inverter (safer, higher estimate)
        user.state = "q_ac_ton"
        self.db.commit()
        self.ask(user)

    def st_q_ac_ton(self, user, msg, text):
        v = self._answer(user, text, "ton_")
        if v is None:
            return
        user.ac_ton = {"1": 1.0, "15": 1.5, "2": 2.0}[v]
        user.state = "q_fridge"
        self.db.commit()
        self.ask(user)

    def st_q_fridge(self, user, msg, text):
        v = self._answer(user, text, "fr_")
        if v is None:
            return
        user.fridge_count = int(v)
        user.state = "q_motor"
        self.db.commit()
        self.ask(user)

    def st_q_motor(self, user, msg, text):
        v = self._answer(user, text, "mo_")
        if v is None:
            return
        user.has_motor = v == "y"
        user.state = "q_heater"
        self.db.commit()
        self.ask(user)

    def st_q_heater(self, user, msg, text):
        v = self._answer(user, text, "he_")
        if v is None:
            return
        user.has_heater = v == "y"
        user.state = "active"
        self.db.commit()
        finalize_household(self.db, user, self.forecast, today=self.today)
        self.send_plan(user)

    # ---------- active users ----------
    def send_plan(self, user: User):
        st, model = status_for(self.db, user, self.today, self.forecast)
        projected = st.projected_total
        tips = ranked_tips(user, model, month_cdd_for(st.cycle_start, user.cycle_days))
        self.wa.send_text(user.wa_id, M.plan_message(st, projected, user.protected, tips))

    def send_status(self, user: User):
        st, _ = status_for(self.db, user, self.today, self.forecast)
        self.wa.send_text(user.wa_id, M.morning_message(st))

    def send_checkin(self, user: User):
        if user.ac_count:
            self.wa.send_list(user.wa_id, M.CHECKIN_AC, "Choose hours", AC_ROWS)
        elif user.has_heater:
            self.wa.send_list(user.wa_id, M.CHECKIN_HEATER, "Choose hours", HEATER_ROWS)
        else:
            self.wa.send_buttons(user.wa_id, M.CHECKIN_GENERAL, GENERAL_BTNS)

    def st_active(self, user: User, msg: Incoming, text: str):
        if text.startswith("ac_") or text.startswith("ht_") or text in CHECKIN_SCALE:
            ac = float(text[3:]) if text.startswith("ac_") else 0.0
            ht = float(text[3:]) if text.startswith("ht_") else 0.0
            row = record_checkin(self.db, user, self.checkin_day, ac, ht, CHECKIN_SCALE.get(text, 1.0))
            st, _ = status_for(self.db, user, self.today + timedelta(days=1)
                               if self.checkin_day == self.today else self.today, self.forecast)
            return self.wa.send_text(user.wa_id, M.checkin_thanks(row.est_units, st))
        if text in ("status", "aaj", "today", "hi", "hello", "salam", "assalam o alaikum"):
            return self.send_status(user)
        if text in ("plan", "tips"):
            return self.send_plan(user)
        if text in ("checkin", "check-in", "check in"):
            return self.send_checkin(user)
        if text in ("help", "menu", "?"):
            return self.wa.send_text(user.wa_id, M.HELP)
        self.wa.send_text(user.wa_id, M.UNKNOWN)
