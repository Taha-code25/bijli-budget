"""Cooling-degree-days (CDD) for Karachi: climatology + live 16-day forecast from Open-Meteo.

CDD for a day = max(0, mean_temp - 24°C). It is the main driver of AC use and therefore
of the month-to-month swing in a Karachi household's units.
"""
import calendar
import logging
from datetime import date, timedelta

import httpx

from app.config import get_settings

log = logging.getLogger(__name__)

CDD_BASE_C = 24.0
HDD_BASE_C = 18.0

# Approximate monthly mean temperature in Karachi (°C), 1991-2020-style normals.
KARACHI_MEAN_TEMP = {
    1: 19.0, 2: 21.5, 3: 25.5, 4: 28.5, 5: 30.5, 6: 31.5,
    7: 30.5, 8: 29.5, 9: 29.0, 10: 28.0, 11: 24.0, 12: 20.5,
}


def climatology_cdd(day: date) -> float:
    return max(0.0, KARACHI_MEAN_TEMP[day.month] - CDD_BASE_C)


def climatology_hdd(day: date) -> float:
    return max(0.0, HDD_BASE_C - KARACHI_MEAN_TEMP[day.month])


def monthly_cdd(year: int, month: int) -> float:
    days = calendar.monthrange(year, month)[1]
    return max(0.0, KARACHI_MEAN_TEMP[month] - CDD_BASE_C) * days


def fetch_forecast_temps(days: int = 16) -> dict[date, float]:
    """Daily mean temperature forecast {date: °C}. Empty dict on any failure."""
    s = get_settings()
    if not s.use_live_weather:
        return {}
    try:
        r = httpx.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": s.city_lat,
                "longitude": s.city_lon,
                "daily": "temperature_2m_max,temperature_2m_min",
                "forecast_days": days,
                "timezone": "Asia/Karachi",
            },
            timeout=10,
        )
        r.raise_for_status()
        d = r.json()["daily"]
        return {
            date.fromisoformat(t): (hi + lo) / 2
            for t, hi, lo in zip(d["time"], d["temperature_2m_max"], d["temperature_2m_min"])
            if hi is not None and lo is not None
        }
    except Exception as e:  # weather is a nice-to-have; never break the bot over it
        log.warning("Open-Meteo forecast failed: %s", e)
        return {}


def cdd_for_range(start: date, end: date, forecast: dict[date, float] | None = None) -> float:
    """Sum of daily CDD over [start, end), using the forecast where we have it."""
    forecast = forecast or {}
    total, d = 0.0, start
    while d < end:
        t = forecast.get(d)
        total += max(0.0, t - CDD_BASE_C) if t is not None else climatology_cdd(d)
        d += timedelta(days=1)
    return total


def cdd_for_day(d: date, forecast: dict[date, float] | None = None) -> float:
    return cdd_for_range(d, d + timedelta(days=1), forecast)
