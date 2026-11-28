"""The Odds API v4: sportsbook prices turned into no-vig consensus probabilities.

Credits: cost = markets x regions. Passing up to 10 bookmakers counts as one region,
so one call for h2h+spreads+totals costs 3 credits per sport.
"""
from __future__ import annotations

from collections import Counter
from statistics import median

import requests

from .model import devig_two_way

API = "https://api.the-odds-api.com/v4"
BOOKS = "pinnacle,draftkings,fanduel,betmgm,williamhill_us,betrivers,bovada,betonlineag,lowvig,espnbet"


def fetch(sport_key: str, api_key: str, timeout: float = 25) -> tuple[list[dict], int | None]:
    r = requests.get(
        f"{API}/sports/{sport_key}/odds/",
        params={"apiKey": api_key, "bookmakers": BOOKS, "markets": "h2h,spreads,totals",
                "oddsFormat": "american", "dateFormat": "iso"},
        timeout=timeout,
    )
    r.raise_for_status()
    left = r.headers.get("x-requests-remaining")
    return r.json(), (int(float(left)) if left else None)


def _pairs(market: dict) -> list[dict]:
    return market.get("outcomes", []) or []


def summarize(events: list[dict]) -> list[dict]:
    """Compact per-event consensus used by the model (and cached in the sheet)."""
    out = []
    for ev in events:
        home, away = ev.get("home_team"), ev.get("away_team")
        h2h = {home: [], away: []}
        pin = {}
        spreads: dict[str, list[tuple[float, float]]] = {home: [], away: []}
        totals: list[tuple[float, float]] = []
        for bk in ev.get("bookmakers", []) or []:
            for m in bk.get("markets", []) or []:
                oc = _pairs(m)
                if len(oc) != 2:
                    continue
                if m.get("key") == "h2h":
                    a, b = oc
                    pa, pb = devig_two_way(a["price"], b["price"])
                    for o, p in ((a, pa), (b, pb)):
                        if o["name"] in h2h:
                            h2h[o["name"]].append(p)
                            if bk.get("key") == "pinnacle":
                                pin[o["name"]] = p
                elif m.get("key") == "spreads":
                    a, b = oc
                    pa, pb = devig_two_way(a["price"], b["price"])
                    for o, p in ((a, pa), (b, pb)):
                        if o["name"] in spreads and o.get("point") is not None:
                            spreads[o["name"]].append((float(o["point"]), p))
                elif m.get("key") == "totals":
                    over = next((o for o in oc if o["name"].lower() == "over"), None)
                    under = next((o for o in oc if o["name"].lower() == "under"), None)
                    if over and under and over.get("point") is not None:
                        po, _ = devig_two_way(over["price"], under["price"])
                        totals.append((float(over["point"]), po))

        def line_consensus(rows):
            if not rows:
                return None
            line = Counter(r[0] for r in rows).most_common(1)[0][0]
            ps = [p for l, p in rows if l == line]
            return {"line": line, "p": median(ps), "n": len(ps)}

        out.append({
            "id": ev.get("id"), "home": home, "away": away, "start": ev.get("commence_time"),
            "ml": {t: (median(v) if v else None) for t, v in h2h.items()},
            "ml_n": min(len(v) for v in h2h.values()) if h2h else 0,
            "ml_spread": {t: (max(v) - min(v) if len(v) > 1 else None) for t, v in h2h.items()},
            "pin": pin,
            "spread": {t: line_consensus(v) for t, v in spreads.items()},
            "total": line_consensus(totals),
        })
    return out
