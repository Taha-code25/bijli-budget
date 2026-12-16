"""Database-backed operations shared by the bot and the n8n job endpoints."""
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.appliances import daily_load
from app.budget import CycleStatus, current_cycle, cycle_status
from app.config import get_settings
from app.crypto import blind_index
from app.forecasting import (
    HouseholdModel,
    calibrate_user,
    choose_threshold,
    fit_household,
    forecast_cycle,
)
from app.models import Bill, CheckIn, MonthlyUsage, Prediction, User
from app.tariff import load_tariff


def find_user(db: Session, wa_id: str) -> User | None:
    return db.scalar(select(User).where(User.wa_id_hash == blind_index(wa_id)))


def get_or_create_user(db: Session, wa_id: str) -> User:
    user = find_user(db, wa_id)
    if not user:
        user = User(wa_id=wa_id, threshold_units=get_settings().default_threshold_units)
        db.add(user)
        db.commit()
    return user


def delete_user_data(db: Session, user: User) -> None:
    """Erase everything stored about a user: profile, bills, usage history, check-ins, forecasts."""
    db.delete(user)  # bills, usage, checkins and predictions cascade
    db.commit()


def history(db: Session, user: User) -> list[tuple[str, int]]:
    rows = db.scalars(select(MonthlyUsage).where(MonthlyUsage.user_id == user.id)
                      .order_by(MonthlyUsage.month)).all()
    return [(r.month, r.units) for r in rows]


def checkins(db: Session, user: User) -> dict[date, float]:
    rows = db.scalars(select(CheckIn).where(CheckIn.user_id == user.id)).all()
    return {r.day: r.est_units for r in rows}


def model_for(db: Session, user: User) -> HouseholdModel:
    return fit_household(user, history(db, user))


def save_bill(db: Session, user: User, ocr: dict, today: date | None = None) -> Bill:
    """Store an extracted bill and its history table. Does not refit (see finalize_household)."""
    previous_bill = db.scalar(select(Bill).where(Bill.user_id == user.id).order_by(Bill.id.desc()))
    bill = Bill(
        user_id=user.id,
        account_last4=ocr.get("account_last4"),
        reading_date_previous=ocr.get("reading_date_previous"),
        reading_date_present=ocr.get("reading_date_present"),
        previous_reading=ocr.get("previous_reading"),
        present_reading=ocr.get("present_reading"),
        units_billed=ocr.get("units_billed"),
        amount_payable=ocr.get("amount_payable"),
        tariff_text=ocr.get("tariff"),
        protected=ocr.get("protected"),
        raw=ocr.get("raw") or {},
    )
    db.add(bill)
    for h in ocr.get("history", []):
        row = db.scalar(select(MonthlyUsage).where(MonthlyUsage.user_id == user.id,
                                                   MonthlyUsage.month == h["month"]))
        if row:
            row.units = h["units"]
        else:
            db.add(MonthlyUsage(user_id=user.id, month=h["month"], units=h["units"]))

    if ocr.get("protected") is not None:
        user.protected = ocr["protected"]
    rp, rc = ocr.get("reading_date_previous"), ocr.get("reading_date_present")
    if rc:
        user.cycle_start = rc
    elif not user.cycle_start:
        user.cycle_start = today or date.today()
    if rp and rc and 20 <= (rc - rp).days <= 40:
        user.cycle_days = (rc - rp).days

    # Score our earlier forecast for the cycle this bill just closed.
    if previous_bill and previous_bill.reading_date_present and ocr.get("units_billed"):
        pred = db.scalar(select(Prediction).where(
            Prediction.user_id == user.id,
            Prediction.cycle_start == previous_bill.reading_date_present).order_by(Prediction.id.desc()))
        if pred:
            pred.actual_units = ocr["units_billed"]
    db.commit()
    return bill


def finalize_household(db: Session, user: User, forecast: dict | None = None,
                       today: date | None = None) -> tuple[HouseholdModel, float]:
    """Refit the model, calibrate, pick the threshold and log this cycle's forecast."""
    today = today or date.today()
    model = model_for(db, user)
    last = db.scalar(select(Bill).where(Bill.user_id == user.id).order_by(Bill.id.desc()))
    calibrate_user(user, model, checkins(db, user),
                   last.reading_date_previous if last else None,
                   last.reading_date_present if last else None,
                   last.units_billed if last else None)
    model = model_for(db, user)  # refit with updated misc/calibration
    start, _, _ = current_cycle(user.cycle_start or today, user.cycle_days, today)
    projected = forecast_cycle(model, start, user.cycle_days, forecast)
    user.threshold_units = choose_threshold(projected, user.protected, load_tariff())
    db.add(Prediction(user_id=user.id, cycle_start=start, predicted_units=round(projected, 1),
                      method=model.method))
    db.commit()
    return model, projected


def record_checkin(db: Session, user: User, day: date, ac_hours: float = 0.0,
                   heater_hours: float = 0.0, scale: float = 1.0) -> CheckIn:
    load = daily_load(user)
    est = round(load.units_for(ac_hours, heater_hours) * scale, 2)
    row = db.scalar(select(CheckIn).where(CheckIn.user_id == user.id, CheckIn.day == day))
    if row:
        row.ac_hours, row.heater_hours, row.est_units = ac_hours, heater_hours, est
    else:
        row = CheckIn(user_id=user.id, day=day, ac_hours=ac_hours, heater_hours=heater_hours, est_units=est)
        db.add(row)
    db.commit()
    return row


def status_for(db: Session, user: User, today: date, forecast: dict | None = None) -> tuple[CycleStatus, HouseholdModel]:
    model = model_for(db, user)
    st = cycle_status(user, model, checkins(db, user), today, forecast, get_settings().safety_margin_units)
    return st, model


def accuracy_report(db: Session, user: User | None = None) -> dict:
    """MAPE of cycle forecasts that now have actual units. Use it in your FYP evaluation."""
    q = select(Prediction).where(Prediction.actual_units.is_not(None))
    if user:
        q = q.where(Prediction.user_id == user.id)
    rows = db.scalars(q).all()
    if not rows:
        return {"n": 0, "mape": None}
    errs = [abs(r.predicted_units - r.actual_units) / r.actual_units for r in rows if r.actual_units]
    return {"n": len(errs), "mape": round(100 * sum(errs) / len(errs), 1)}


def onboarded_users(db: Session) -> list[User]:
    return list(db.scalars(select(User).where(User.state == "active", User.active.is_(True))).all())


def month_cdd_for(start: date, days: int) -> float:
    from app.weather import cdd_for_range

    return cdd_for_range(start, start + timedelta(days=days))
