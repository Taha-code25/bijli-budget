"""Bill-cost estimates from a configurable slab table (app/data/tariff.json).

Estimates cover the energy charge only (no fixed charge, FCA or taxes), so they are
for comparing scenarios ("what crossing 200 costs you"), not for predicting the exact bill.
"""
import json
from functools import lru_cache
from pathlib import Path

from app.config import get_settings


@lru_cache
def load_tariff(path: str | None = None) -> dict:
    p = Path(path or get_settings().tariff_file)
    return json.loads(p.read_text(encoding="utf-8"))


def _cost(units: float, table: dict) -> float:
    slabs = table["slabs"]
    if units <= 0:
        return 0.0
    if table.get("mode") == "flat":
        for s in slabs:
            if s["upto"] is None or units <= s["upto"]:
                return units * s["rate"]
    # telescopic: each slab's units at that slab's rate
    total, lower = 0.0, 0
    for s in slabs:
        upper = s["upto"] if s["upto"] is not None else float("inf")
        if units > lower:
            total += (min(units, upper) - lower) * s["rate"]
        lower = upper
        if units <= upper:
            break
    return total


def energy_cost(units: float, protected: bool, tariff: dict | None = None) -> float:
    t = tariff or load_tariff()
    if protected and units <= t["protected_limit"]:
        return round(_cost(units, t["protected"]), 0)
    return round(_cost(units, t["unprotected"]), 0)


def crossing_penalty(tariff: dict | None = None) -> dict:
    """What a protected household loses by going from the limit to limit+1 units.

    Returns the one-month jump and a rough total over the months needed to regain status
    (assumes they then stay right at the limit, using unprotected rates for those months).
    """
    t = tariff or load_tariff()
    limit = t["protected_limit"]
    at_limit = energy_cost(limit, True, t)
    over = energy_cost(limit + 1, False, t)
    monthly_extra = energy_cost(limit, False, t) - at_limit
    months = t.get("protected_months_to_regain", 6)
    return {
        "one_month_jump": round(over - at_limit),
        "six_month_extra": round((over - at_limit) + monthly_extra * months),
        "months_to_regain": months,
    }
