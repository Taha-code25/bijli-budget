from datetime import date, datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.crypto import EncryptedString, blind_index
from app.db import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    # The WhatsApp number is personal data: stored encrypted, found via a keyed hash (see app/crypto.py).
    # The WhatsApp profile name is deliberately not stored at all.
    wa_id: Mapped[str] = mapped_column(EncryptedString(255))
    wa_id_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    state: Mapped[str] = mapped_column(String(32), default="new")  # bot conversation state
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    # Billing cycle / threshold
    threshold_units: Mapped[int] = mapped_column(Integer, default=200)
    protected: Mapped[bool | None] = mapped_column(Boolean)
    cycle_start: Mapped[date | None] = mapped_column(Date)  # last meter-reading date on bill
    cycle_days: Mapped[int] = mapped_column(Integer, default=30)

    # Household appliances (onboarding questions)
    ac_count: Mapped[int] = mapped_column(Integer, default=0)
    ac_ton: Mapped[float] = mapped_column(Float, default=1.5)
    ac_inverter: Mapped[bool] = mapped_column(Boolean, default=False)
    fridge_count: Mapped[int] = mapped_column(Integer, default=1)
    has_motor: Mapped[bool] = mapped_column(Boolean, default=True)
    has_heater: Mapped[bool] = mapped_column(Boolean, default=False)

    # Learned per-household parameters (updated on every new bill)
    misc_kwh_day: Mapped[float | None] = mapped_column(Float)   # lights, fans, TV, iron...
    calibration_factor: Mapped[float] = mapped_column(Float, default=1.0)
    typical_ac_hours: Mapped[float | None] = mapped_column(Float)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    bills: Mapped[list["Bill"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    usage: Mapped[list["MonthlyUsage"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    checkins: Mapped[list["CheckIn"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    predictions: Mapped[list["Prediction"]] = relationship(cascade="all, delete-orphan")

    @validates("wa_id")
    def _index_wa_id(self, _key, value: str) -> str:
        self.wa_id_hash = blind_index(value)
        return value


class Bill(Base):
    """One uploaded bill photo, as extracted by the vision model."""

    __tablename__ = "bills"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    account_last4: Mapped[str | None] = mapped_column(String(4))  # we never store the full number
    reading_date_previous: Mapped[date | None] = mapped_column(Date)
    reading_date_present: Mapped[date | None] = mapped_column(Date)
    previous_reading: Mapped[int | None] = mapped_column(Integer)
    present_reading: Mapped[int | None] = mapped_column(Integer)
    units_billed: Mapped[int | None] = mapped_column(Integer)
    amount_payable: Mapped[float | None] = mapped_column(Float)
    tariff_text: Mapped[str | None] = mapped_column(String(64))
    protected: Mapped[bool | None] = mapped_column(Boolean)
    raw: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    user: Mapped[User] = relationship(back_populates="bills")


class MonthlyUsage(Base):
    """Units per billing month, from bill history tables."""

    __tablename__ = "monthly_usage"
    __table_args__ = (UniqueConstraint("user_id", "month"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    month: Mapped[str] = mapped_column(String(7))  # "YYYY-MM"
    units: Mapped[int] = mapped_column(Integer)

    user: Mapped[User] = relationship(back_populates="usage")


class CheckIn(Base):
    """Daily self-report (AC hours etc.) used to track the current cycle."""

    __tablename__ = "checkins"
    __table_args__ = (UniqueConstraint("user_id", "day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    day: Mapped[date] = mapped_column(Date)
    ac_hours: Mapped[float] = mapped_column(Float, default=0)
    heater_hours: Mapped[float] = mapped_column(Float, default=0)
    est_units: Mapped[float] = mapped_column(Float, default=0)

    user: Mapped[User] = relationship(back_populates="checkins")


class Prediction(Base):
    """Cycle forecasts, kept so we can measure accuracy (MAPE) when the real bill arrives."""

    __tablename__ = "predictions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    cycle_start: Mapped[date] = mapped_column(Date)
    predicted_units: Mapped[float] = mapped_column(Float)
    actual_units: Mapped[int | None] = mapped_column(Integer)
    method: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ProcessedMessage(Base):
    """Meta retries webhooks; this stops us handling a message twice."""

    __tablename__ = "processed_messages"

    wa_message_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
