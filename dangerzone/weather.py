"""Kickoff wind for outdoor games (Open-Meteo, free, no key) and its effect on totals.

Evidence (Football Study Hall, 7,323 NFL games since 2005): unders hit 50% below 10 mph,
about 55% above 10 mph and about 58% above 15 mph, measured against the closing total,
i.e. after the market's own weather adjustment. A shift of the expected total of
0.25 points per mph above 8 mph (capped at 3.5) reproduces that roughly with a 13.5-point
standard deviation. Applied to football totals only.
"""
from __future__ import annotations

from datetime import datetime, timezone

import requests

GEO = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST = "https://api.open-meteo.com/v1/forecast"
FOOTBALL = {"NFL", "NCAAF"}


def total_shift(sport: str, wind_mph: float | None) -> float:
    if sport not in FOOTBALL or wind_mph is None:
        return 0.0
    return -min(3.5, max(0.0, 0.25 * (wind_mph - 8)))


def kickoff_wind(city: str, state: str, kickoff: datetime) -> float | None:
    """Forecast 10 m wind speed (mph) at the kickoff hour, or None if unavailable."""
    try:
        g = requests.get(GEO, params={"name": city, "count": 5, "country_code": "US"}, timeout=15).json()
        places = g.get("results") or []
        pick = next((p for p in places if state and state.lower() in str(p.get("admin1", "")).lower()), None) \
            or (places[0] if places else None)
        if not pick:
            return None
        day = kickoff.astimezone(timezone.utc).strftime("%Y-%m-%d")
        f = requests.get(FORECAST, params={"latitude": pick["latitude"], "longitude": pick["longitude"],
                                           "hourly": "wind_speed_10m", "wind_speed_unit": "mph",
                                           "timezone": "UTC", "start_date": day, "end_date": day},
                         timeout=15).json()
        hours = (f.get("hourly") or {}).get("time") or []
        winds = (f.get("hourly") or {}).get("wind_speed_10m") or []
        target = kickoff.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00")
        for t, w in zip(hours, winds):
            if t == target:
                return float(w)
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None
    return None
