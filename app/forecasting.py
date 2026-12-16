"""Household consumption model.

Each household is modelled as

    units(period) = base_kwh_per_day * days + k * CDD(period)

- base_kwh_per_day: fridge, motor, lights, fans, TV... (roughly weather-independent)
- k: extra units per cooling-degree-day (mostly AC)

With 4+ months of bill history (and some seasonal spread) we fit base and k by least
squares. With less history we take k from the appliance survey and fit only the base.
With no history at all we use the appliance survey alone. Every new bill refits the model
and corrects the check-in-based estimates (calibration_factor).
"""
from dataclasses import dataclass
from datetime import date, timedelta

from app.appliances import daily_load
from app.weather import cdd_for_day, cdd_for_range, monthly_cdd

# The units on a bill labelled month M were mostly used in month M-1
# (KE reads meters through the month and bills the following month).
BILL_MONTH_LAG = 1
# Prior: how many hours a household runs one AC per cooling-degree-day.
# (June in Karachi ≈ 7.5 CDD/day → ~7.5 h of AC a day.)
AC_HOURS_PER_CDD = 1.0


@dataclass
class HouseholdModel:
    base_per_day: float
    k_per_cdd: float
    method: str        # "fitted" | "partial" | "appliance_only"
    n_months: int

    def expected_day(self, d: date, forecast: dict | None = None) -> float:
        return self.base_per_day + self.k_per_cdd * cdd_for_day(d, forecast)

    def expected_range(self, start: date, end: date, forecast: dict | None = None) -> float:
        days = (end - start).days
        return self.base_per_day * days + self.k_per_cdd * cdd_for_range(start, end, forecast)


def _consumption_month(label: str) -> tuple[int, int, int]:
    """'2026-07' bill month -> (year, month, days) of the month the units were used."""
    y, m = int(label[:4]), int(label[5:7])
    m -= BILL_MONTH_LAG
    while m < 1:
        m += 12
        y -= 1
    import calendar

    return y, m, calendar.monthrange(y, m)[1]


def _ols(xs: list[tuple[float, float]], ys: list[float]) -> tuple[float, float] | None:
    """Least squares for y = a*x1 + b*x2 (no intercept). Returns (a, b) or None if singular."""
    s11 = sum(x[0] * x[0] for x in xs)
    s12 = sum(x[0] * x[1] for x in xs)
    s22 = sum(x[1] * x[1] for x in xs)
    t1 = sum(x[0] * y for x, y in zip(xs, ys))
    t2 = sum(x[1] * y for x, y in zip(xs, ys))
    det = s11 * s22 - s12 * s12
    if abs(det) < 1e-9:
        return None
    return (t1 * s22 - t2 * s12) / det, (s11 * t2 - s12 * t1) / det


def fit_household(user, history: list[tuple[str, int]]) -> HouseholdModel:
    """history: [("YYYY-MM" bill month, units), ...]"""
    load = daily_load(user)
    k_prior = load.ac_kwh_per_hour * AC_HOURS_PER_CDD
    rows = []
    for label, units in history:
        if units is None or units <= 0:
            continue
        y, m, days = _consumption_month(label)
        rows.append((days, monthly_cdd(y, m), float(units)))

    if not rows:
        return HouseholdModel(load.base_kwh, k_prior, "appliance_only", 0)

    cdds = [r[1] for r in rows]
    spread = max(cdds) - min(cdds)
    if len(rows) >= 4 and spread >= 60:
        fit = _ols([(r[0], r[1]) for r in rows], [r[2] for r in rows])
        if fit is not None:
            base, k = fit
            if base >= 0.5 and k >= 0:
                return HouseholdModel(base, k, "fitted", len(rows))
            # Implausible fit (e.g. negative AC effect from noisy data): fall through.

    # Partial: trust the appliance prior for k, learn the base from the bills.
    k = k_prior if user.ac_count > 0 else 0.0
    bases = [(units - k * cdd) / days for days, cdd, units in rows]
    base = max(0.5, sum(bases) / len(bases))
    return HouseholdModel(base, k, "partial", len(rows))


def forecast_cycle(model: HouseholdModel, start: date, days: int, forecast: dict | None = None) -> float:
    return model.expected_range(start, start + timedelta(days=days), forecast)


def calibrate_user(user, model: HouseholdModel, checkin_units_by_day: dict[date, float],
                   cycle_start: date | None, cycle_end: date | None, actual_units: int | None) -> None:
    """Update the household's learned parameters after a new bill arrives.

    1. misc_kwh_day  <- fitted base minus fridge/motor (so AC-hour budgets use real base load)
    2. typical_ac_hours per CDD <- fitted k / AC kWh per hour
    3. calibration_factor <- how far the check-in estimates were from the real bill
    """
    from app.appliances import FRIDGE_KWH_DAY, MOTOR_KWH_DAY, ac_kwh_per_hour

    if model.method in ("fitted", "partial"):
        known = user.fridge_count * FRIDGE_KWH_DAY + (MOTOR_KWH_DAY if user.has_motor else 0.0)
        user.misc_kwh_day = round(max(0.5, model.base_per_day / (user.calibration_factor or 1.0) - known), 2)
    if model.method == "fitted" and user.ac_count > 0:
        per_ac = ac_kwh_per_hour(user.ac_ton, user.ac_inverter)
        user.typical_ac_hours = round(model.k_per_cdd / per_ac, 2)

    if not (cycle_start and cycle_end and actual_units):
        return
    days = (cycle_end - cycle_start).days
    covered = [d for d in checkin_units_by_day if cycle_start <= d < cycle_end]
    if days <= 0 or len(covered) < days * 0.5:
        return  # not enough check-ins in that cycle to judge them
    est = sum(checkin_units_by_day[d] for d in covered)
    d = cycle_start
    while d < cycle_end:
        if d not in checkin_units_by_day:
            est += model.expected_day(d)
        d += timedelta(days=1)
    if est <= 0:
        return
    ratio = actual_units / est
    # Move halfway towards the observed ratio; keep it in a sane band.
    new = (user.calibration_factor or 1.0) * ratio ** 0.5
    user.calibration_factor = round(min(1.6, max(0.6, new)), 3)


def choose_threshold(projected_units: float, protected: bool | None, tariff: dict) -> int:
    """Protected (or close to 200): aim for 200. Otherwise aim for the slab boundary below."""
    limit = tariff["protected_limit"]
    if protected or projected_units <= limit * 1.15:
        return limit
    bounds = [s["upto"] for s in tariff["unprotected"]["slabs"] if s["upto"]]
    below = [b for b in bounds if b < projected_units and b >= projected_units * 0.85]
    return max(below) if below else int(round(projected_units / 10.0) * 10)
