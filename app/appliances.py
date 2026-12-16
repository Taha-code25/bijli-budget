"""Typical appliance consumption, used to turn a units budget into "hours of AC".

Numbers are typical values for Karachi homes; each household's own bills correct them
through `misc_kwh_day` and `calibration_factor` (see forecasting.calibrate_user).
"""
from dataclasses import dataclass

# kWh per hour of AC running, by tonnage. Inverter figures assume moderate settings (26°C).
AC_KWH_PER_HOUR = {
    1.0: {"inverter": 0.7, "non_inverter": 1.2},
    1.5: {"inverter": 1.0, "non_inverter": 1.8},
    2.0: {"inverter": 1.3, "non_inverter": 2.4},
}
FRIDGE_KWH_DAY = 1.3
MOTOR_KWH_DAY = 0.45            # ~0.75 kW pump, ~35 min a day
HEATER_KWH_PER_HOUR = 1.5       # electric room heater / geyser element
DEFAULT_MISC_KWH_DAY = 2.0      # lights, fans, TV, router, chargers, iron, washing machine


def ac_kwh_per_hour(ton: float, inverter: bool) -> float:
    nearest = min(AC_KWH_PER_HOUR, key=lambda t: abs(t - ton))
    return AC_KWH_PER_HOUR[nearest]["inverter" if inverter else "non_inverter"]


@dataclass
class DailyLoad:
    base_kwh: float           # everything that isn't AC/heater (fridge, motor, misc)
    ac_kwh_per_hour: float    # all ACs together, per hour of "AC time"
    heater_kwh_per_hour: float

    def units_for(self, ac_hours: float = 0.0, heater_hours: float = 0.0) -> float:
        return self.base_kwh + ac_hours * self.ac_kwh_per_hour + heater_hours * self.heater_kwh_per_hour


def daily_load(user, misc_kwh_day: float | None = None) -> DailyLoad:
    """Build a household's daily load model from its onboarding answers.

    `ac_hours` in check-ins means hours that *one* AC ran; with several ACs we assume
    the extra units run about half as long as the main one.
    """
    misc = misc_kwh_day if misc_kwh_day is not None else (user.misc_kwh_day or DEFAULT_MISC_KWH_DAY)
    base = user.fridge_count * FRIDGE_KWH_DAY + (MOTOR_KWH_DAY if user.has_motor else 0.0) + misc
    per_ac = ac_kwh_per_hour(user.ac_ton, user.ac_inverter)
    ac_factor = 0 if user.ac_count == 0 else 1 + 0.5 * (user.ac_count - 1)
    cal = user.calibration_factor or 1.0
    return DailyLoad(
        base_kwh=base * cal,
        ac_kwh_per_hour=per_ac * ac_factor * cal,
        heater_kwh_per_hour=(HEATER_KWH_PER_HOUR if user.has_heater else 0.0) * cal,
    )
