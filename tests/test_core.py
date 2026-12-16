from datetime import date, timedelta
from types import SimpleNamespace

from app.bill_ocr import normalize
from app.budget import cycle_status, ranked_tips
from app.forecasting import HouseholdModel, choose_threshold, fit_household
from app.tariff import crossing_penalty, energy_cost, load_tariff
from app.weather import monthly_cdd


def household(**kw):
    base = dict(ac_count=1, ac_ton=1.5, ac_inverter=False, fridge_count=1, has_motor=True,
                has_heater=False, misc_kwh_day=None, calibration_factor=1.0, threshold_units=200,
                cycle_start=date(2026, 12, 4), cycle_days=30, protected=True)
    base.update(kw)
    return SimpleNamespace(**base)


def test_tariff_protected_is_telescopic():
    assert energy_cost(150, True) == round(100 * 10.54 + 50 * 13.01)


def test_tariff_unprotected_flat_and_cliff():
    assert energy_cost(201, False) == round(201 * 33.10)
    p = crossing_penalty()
    assert p["one_month_jump"] > 3000 and p["six_month_extra"] > p["one_month_jump"]


def test_fit_recovers_synthetic_household():
    base, k = 5.0, 0.6
    hist = []
    for m in range(2, 14):  # bill months Feb..Jan(next year): usage months Jan..Dec
        y, mm = (2025, m) if m <= 12 else (2026, m - 12)
        uy, um = (y, mm - 1) if mm > 1 else (y - 1, 12)
        import calendar
        days = calendar.monthrange(uy, um)[1]
        hist.append((f"{y}-{mm:02d}", round(base * days + k * monthly_cdd(uy, um))))
    model = fit_household(household(), hist)
    assert model.method == "fitted"
    assert abs(model.base_per_day - base) < 0.2 and abs(model.k_per_cdd - k) < 0.05


def test_fit_falls_back_with_little_history():
    assert fit_household(household(), []).method == "appliance_only"
    assert fit_household(household(), [("2026-12", 140)]).method == "partial"


def test_cycle_status_safe_vs_over():
    user = household()
    calm = HouseholdModel(base_per_day=4.0, k_per_cdd=0.5, method="fitted", n_months=12)
    st = cycle_status(user, calm, {}, date(2026, 12, 16))
    assert st.status == "safe" and st.day_number == 13 and st.days_left == 18
    assert st.ac_hours_allowed is not None and st.ac_hours_allowed > 0

    heavy = {date(2026, 12, 4) + timedelta(days=i): 12.0 for i in range(12)}  # 144 units in 12 days
    st2 = cycle_status(user, calm, heavy, date(2026, 12, 16))
    assert st2.status == "over"
    assert st2.daily_allowance < st.daily_allowance


def test_cycle_rolls_over_when_bill_is_stale():
    user = household(cycle_start=date(2026, 10, 1))
    st = cycle_status(user, HouseholdModel(4, 0, "fitted", 12), {}, date(2026, 12, 16))
    assert st.stale_bill and st.cycle_start == date(2026, 11, 30)


def test_threshold_choice():
    t = load_tariff()
    assert choose_threshold(180, True, t) == 200
    assert choose_threshold(430, False, t) == 400


def test_tips_are_ranked_and_household_specific():
    tips = ranked_tips(household(has_heater=True), HouseholdModel(4, 0.6, "fitted", 12), month_cdd=150)
    assert len(tips) == 3
    assert tips[0].units_per_month >= tips[-1].units_per_month
    no_ac = ranked_tips(household(ac_count=0), HouseholdModel(4, 0, "fitted", 12), month_cdd=150)
    assert not any("AC" in t.text for t in no_ac)


def test_ocr_normalize():
    out = normalize({
        "account_number": "0400012345678", "reading_date_present": "04-12-2026",
        "previous_reading": "10,000", "present_reading": "10140", "units_billed": 150,
        "bill_month": "2026-12", "history": [{"month": "2026-11", "units": "165"}, {"month": "bad", "units": 1}],
    })
    assert out["account_last4"] == "5678"
    assert out["reading_date_present"] == date(2026, 12, 4)
    assert any("units billed" in w for w in out["warnings"])
    assert {"month": "2026-12", "units": 150} in out["history"]
    assert all(h["month"] != "bad" for h in out["history"])
