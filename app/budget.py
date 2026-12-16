"""Where is the household in its billing cycle, and what can it afford today?"""
from dataclasses import dataclass, field
from datetime import date, timedelta

from app.appliances import daily_load
from app.forecasting import HouseholdModel


@dataclass
class CycleStatus:
    cycle_start: date
    cycle_end: date
    day_number: int             # 1-based day of the cycle
    days_left: int              # including today
    units_so_far: float
    projected_total: float
    threshold: int
    target: int                 # threshold minus safety margin
    daily_allowance: float      # units/day to finish exactly at target
    ac_hours_allowed: float | None
    heater_hours_allowed: float | None
    status: str                 # safe | tight | over
    checkin_coverage: float     # share of past days with a check-in
    stale_bill: bool            # cycle rolled past the last bill; ask for the new one
    notes: list[str] = field(default_factory=list)


def current_cycle(cycle_start: date, cycle_days: int, today: date) -> tuple[date, date, bool]:
    start, stale = cycle_start, False
    while today >= start + timedelta(days=cycle_days):
        start += timedelta(days=cycle_days)
        stale = True
    return start, start + timedelta(days=cycle_days), stale


def cycle_status(user, model: HouseholdModel, checkins: dict[date, float], today: date,
                 forecast: dict | None = None, safety_margin: int = 8) -> CycleStatus:
    start, end, stale = current_cycle(user.cycle_start or today, user.cycle_days, today)
    past_days = (today - start).days
    so_far, covered = 0.0, 0
    d = start
    while d < today:
        if d in checkins:
            so_far += checkins[d]
            covered += 1
        else:
            so_far += model.expected_day(d, forecast)
        d += timedelta(days=1)
    remaining_expected = model.expected_range(today, end, forecast)
    projected = so_far + remaining_expected

    threshold = user.threshold_units
    target = max(0, threshold - safety_margin)
    days_left = max(1, (end - today).days)
    allowance = (target - so_far) / days_left

    load = daily_load(user)
    ac_hours = heater_hours = None
    spare = allowance - model.base_per_day  # learned non-AC load
    if user.ac_count > 0 and load.ac_kwh_per_hour > 0:
        ac_hours = round(max(0.0, min(24.0, spare / load.ac_kwh_per_hour)), 1)
    if user.has_heater and load.heater_kwh_per_hour > 0:
        heater_hours = round(max(0.0, min(24.0, spare / load.heater_kwh_per_hour)), 1)

    if projected <= target:
        status = "safe"
    elif projected <= threshold:
        status = "tight"
    else:
        status = "over"

    notes = []
    if allowance < model.base_per_day:
        notes.append("allowance_below_base")  # even with zero AC they will cross
    return CycleStatus(
        cycle_start=start, cycle_end=end, day_number=past_days + 1, days_left=days_left,
        units_so_far=round(so_far, 1), projected_total=round(projected, 1),
        threshold=threshold, target=target, daily_allowance=round(allowance, 1),
        ac_hours_allowed=ac_hours, heater_hours_allowed=heater_hours, status=status,
        checkin_coverage=round(covered / past_days, 2) if past_days else 1.0,
        stale_bill=stale, notes=notes,
    )


@dataclass
class Tip:
    text: str
    units_per_month: float


def ranked_tips(user, model: HouseholdModel, month_cdd: float, limit: int = 3) -> list[Tip]:
    """Tips for this household, ranked by estimated units saved per month."""
    load = daily_load(user)
    ac_month = model.k_per_cdd * month_cdd  # units the AC will use this month
    tips: list[Tip] = []
    if user.ac_count > 0 and ac_month > 5:
        tips.append(Tip("Set the AC to 26°C and run a ceiling fan with it, instead of 18–20°C.", ac_month * 0.15))
        tips.append(Tip("Use the AC sleep timer so it switches off ~2 hours before you wake up.",
                        min(ac_month * 0.25, 2 * load.ac_kwh_per_hour * 30)))
        if not user.ac_inverter:
            tips.append(Tip("Clean the AC filters every 2 weeks; dusty filters make it work harder.", ac_month * 0.07))
            tips.append(Tip("Long-term: an inverter AC uses roughly 40% less for the same cooling.", ac_month * 0.4))
    if user.has_heater:
        heater_month = load.heater_kwh_per_hour * 2 * 30
        tips.append(Tip("Use the gas geyser/heater instead of the electric one where you can.", heater_month * 0.6))
    if user.fridge_count:
        tips.append(Tip("Keep the fridge at a middle setting and check the door seal closes tight.",
                        0.25 * 30 * user.fridge_count))
    misc = user.misc_kwh_day or 2.0
    tips.append(Tip("Switch any old tube lights or bulbs to LED.", misc * 30 * 0.08))
    tips.append(Tip("Iron clothes in one batch a week instead of a few pieces every day.", 3.0))
    if user.has_motor:
        tips.append(Tip("Run the water motor once a day and fill the tank fully, rather than many short runs.", 2.0))
    tips.sort(key=lambda t: t.units_per_month, reverse=True)
    return tips[:limit]
