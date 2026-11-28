"""ESPN public site API (unofficial, best effort): win probabilities, injuries, news.

These endpoints are undocumented and can change. Every call here fails soft: on any
error the engine just runs without ratings or news for that game.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import requests

BASE = "https://site.api.espn.com/apis/site/v2/sports"
PATHS = {
    "NFL": "football/nfl",
    "NCAAF": "football/college-football",
    "NBA": "basketball/nba",
    "NCAAB": "basketball/mens-college-basketball",
    "MLB": "baseball/mlb",
}


def _get(url: str, params: dict | None = None) -> dict:
    try:
        r = requests.get(url, params=params, timeout=15)
        if r.ok:
            return r.json()
    except (requests.RequestException, ValueError):
        pass
    return {}


def scoreboard(sport: str, day: datetime) -> list[dict]:
    data = _get(f"{BASE}/{PATHS[sport]}/scoreboard", {"dates": day.strftime("%Y%m%d"), "limit": 300})
    games = []
    for ev in data.get("events", []) or []:
        comp = (ev.get("competitions") or [{}])[0]
        teams = {c.get("homeAway"): (c.get("team") or {}).get("displayName") for c in comp.get("competitors", [])}
        games.append({"id": ev.get("id"), "home": teams.get("home"), "away": teams.get("away"),
                      "start": ev.get("date"), "status": ((ev.get("status") or {}).get("type") or {}).get("state")})
    return games


def summary(sport: str, event_id: str) -> dict:
    """Returns {'home_p': float|None, 'away_p': float|None, 'injuries': [...]}."""
    data = _get(f"{BASE}/{PATHS[sport]}/summary", {"event": event_id})
    out = {"home_p": None, "away_p": None, "injuries": [], "venue": {}}
    v = ((data.get("gameInfo") or {}).get("venue") or {})
    addr = v.get("address") or {}
    out["venue"] = {"name": v.get("fullName"), "city": addr.get("city"), "state": addr.get("state"),
                    "indoor": bool(v.get("indoor")) if v.get("indoor") is not None else None}
    pred = data.get("predictor") or {}
    for side, key in (("homeTeam", "home_p"), ("awayTeam", "away_p")):
        try:
            out[key] = float((pred.get(side) or {}).get("gameProjection")) / 100
        except (TypeError, ValueError):
            pass
    for team in data.get("injuries", []) or []:
        tname = (team.get("team") or {}).get("displayName")
        for inj in team.get("injuries", []) or []:
            ath = inj.get("athlete") or {}
            out["injuries"].append({
                "team": tname, "player": ath.get("displayName"),
                "position": ((ath.get("position") or {}).get("abbreviation")),
                "status": inj.get("status"), "date": inj.get("date"),
                "detail": (inj.get("details") or {}).get("type")
                or ((inj.get("type") or {}).get("description") if isinstance(inj.get("type"), dict) else None),
            })
    return out


def news(sport: str, limit: int = 15) -> list[dict]:
    data = _get(f"{BASE}/{PATHS[sport]}/news", {"limit": limit})
    items = []
    for a in data.get("articles", []) or []:
        items.append({"time": a.get("published"), "headline": a.get("headline"),
                      "url": ((a.get("links") or {}).get("web") or {}).get("href")})
    return items


def recent_outs(injuries: list[dict], team: str, hours: int = 24, positions: set | None = None) -> list[dict]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    res = []
    for i in injuries:
        if i.get("team") != team or str(i.get("status", "")).lower() != "out":
            continue
        if positions and str(i.get("position") or "").upper() not in positions:
            continue
        try:
            when = datetime.fromisoformat(str(i.get("date")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when >= cutoff:
            res.append(i)
    return res
