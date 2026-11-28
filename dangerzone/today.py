"""The "Today" tab: a plain-English card of current picks, grouped by sport, with an
"I bet this" checkbox. Ticking a box logs the bet on Bets (Source "Kalshi fill") at the
next engine run; unticking removes it again.

Layout (columns A-N), rewritten every run, checkbox state carried over by Pick ID:
  A I bet this | B Starts | C Game | D The bet | E Type | F Price now (c) | G Bid (c)
  H Max price (c) | I Win chance | J Value (c) | K Grade | L Why it's good
  M Contracts for $10 | N Pick ID
Optional overrides you can type on the Picks tab (S: contracts, R: max price) still work.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta

from .model import cost_cents, default_max_price, edge_cents
from .sheet import pt_str

SPORT_ORDER = ["NFL", "NCAAF", "NBA", "NCAAB", "MLB"]
SPORT_NAME = {"NFL": "NFL", "NCAAF": "College football", "NBA": "NBA", "NCAAB": "College basketball", "MLB": "MLB"}
HEADER = ["I bet this", "Starts", "Game", "The bet", "Type", "Buy now (c)", "Post limit at (c)", "Max price (c)",
          "Win chance", "Value (c)", "Grade", "Why it's good", "Contracts for $10", "Pick ID"]

WHY = {
    "sharp_move": "sportsbook line has moved this way since it opened (sharp money)",
    "power_rating": "ESPN's model rates this side higher than Kalshi's price",
    "pinnacle_edge": "Pinnacle, the sharpest sportsbook, prices it above Kalshi",
    "consensus_tight": "all major sportsbooks agree on the price",
    "injury_news": "the other team's QB was just ruled out",
    "weather": "weather favors this side",
    "player_form": "recent player production favors this side",
    "rivalry_context": "rivalry/situation context supports it",
}


def _other(game: str, team: str) -> str:
    away, _, home = game.partition(" @ ")
    return home if team == away else away if team == home else f"not {team}"


def plain_bet(contract: str, game: str) -> tuple[str, str]:
    """('Arizona Cardinals +2.5', 'Spread') from the engine's contract text."""
    c = (contract or "").strip()
    neg = c.startswith("NOT ")
    body = c[4:] if neg else c
    m = re.match(r"^(.+) to win$", body)
    if m:
        team = m.group(1)
        return (f"{_other(game, team)} to win" if neg else f"{team} to win"), "Winner"
    m = re.match(r"^(.+) wins by more than ([\d.]+)$", body)
    if m:
        team, k = m.group(1), float(m.group(2))
        if neg:
            return f"{_other(game, team)} +{k:g} (doesn't lose by {math.floor(k) + 1}+)", "Spread"
        return f"{team} -{k:g} (wins by {math.floor(k) + 1}+)", "Spread"
    m = re.match(r"^Total over ([\d.]+)$", body)
    if m:
        k = float(m.group(1))
        return (f"Under {k:g} total points" if neg else f"Over {k:g} total points"), "Total"
    return c, "Other"


def why_text(signals: str, fair: float | None, price: float | None, notes: str = "") -> str:
    parts = []
    if fair is not None and price is not None:
        parts.append(f"Fair chance {fair * 100:.0f}% vs Kalshi {price:g}c")
    for s in [x.strip() for x in str(signals or "").split(",") if x.strip()]:
        if s in WHY:
            parts.append(WHY[s])
    if notes:
        parts.append(str(notes))
    text = "; ".join(parts)
    return text[:1].upper() + text[1:] if text else ""


def build(picks: list[dict], live: dict, settings: dict, now: datetime, checked: dict) -> tuple[list[list], list[int], list[int]]:
    """Returns (rows, header_row_indexes, checkbox_row_indexes) for the Today tab (0-based within the rows)."""
    coef = settings["fee_coef"]
    budget = min(settings.get("max_order") or 10, 10_000)
    current = [p for p in picks if p.get("start") and p["start"] > now - timedelta(hours=4)]
    rows, heads, boxes = [["Today's picks", "", "", "", "", "", "", "", "", "", "", "", "", ""],
                         [f"Updated {pt_str(now)[5:16]} PT. Best practice: post a limit order at the 'Post limit at' price (cheaper fee, no spread). Never pay above the max. Tick 'I bet this' after you bet.", *[""] * 13],
                         [""] * 14], [0], []
    for sport in SPORT_ORDER + sorted({p["sport"] for p in current} - set(SPORT_ORDER)):
        group = sorted([p for p in current if p["sport"] == sport], key=lambda p: (p["start"], -(p.get("edge") or 0)))
        if not group:
            continue
        heads.append(len(rows))
        rows.append([f"{SPORT_NAME.get(sport, sport)}  ({len(group)} pick{'s' if len(group) != 1 else ''})", *[""] * 13])
        heads.append(len(rows))
        rows.append(HEADER)
        for p in group:
            cur = live.get((p["ticker"], p["side"])) or {}
            price = cur.get("ask") or p.get("price")
            fair = cur.get("fair") or p.get("fair")
            post = cur.get("post") or p.get("price")
            min_edge = settings["sports"].get(sport, {}).get("min_edge", 3)
            mx = p.get("max_price") or (default_max_price(fair, min_edge, coef) if fair else "")
            mcoef = settings.get("maker_fee_coef", 0.0175)
            val = round(edge_cents(fair, post, mcoef), 1) if fair and post else ""
            n = int(budget // (cost_cents(post, mcoef) / 100)) if post else ""
            bet, kind = plain_bet(p.get("contract", ""), p.get("game", ""))
            if post and mx and post > mx:
                bet += "  [price moved above max: skip]"
            boxes.append(len(rows))
            rows.append([bool(checked.get(p["id"], {}).get("checked")), pt_str(p["start"])[:16], p.get("game", ""), bet,
                         kind, price or "", post or "", mx, round(fair, 4) if fair else "", val,
                         p.get("grade", ""), why_text(p.get("signals", ""), fair, price, p.get("notes", "")), n, p["id"]])
        rows.append([""] * 14)
    if not boxes:
        rows.append(["No picks right now. That's normal: the model only flags bets with a real edge. Check again after the morning scout and engine runs.", *[""] * 13])
    return rows, heads, boxes


def ledger_rows(checked_ids: dict, picks_by_id: dict, existing_bet_ids: set, settings: dict, now: datetime) -> list[list]:
    """Bets rows for newly ticked picks."""
    coef = settings["fee_coef"]
    out = []
    for pid, info in checked_ids.items():
        bid_id = f"{pid}-me"
        p = picks_by_id.get(pid)
        if not info.get("checked") or bid_id in existing_bet_ids or not p:
            continue
        price = info.get("price") or p.get("price")
        n = info.get("contracts") or int(min(settings.get("max_order") or 10, 10_000) // (cost_cents(price, coef) / 100))
        fee = round(n * coef * price * (100 - price) / 10000, 2)
        bet, _ = plain_bet(p.get("contract", ""), p.get("game", ""))
        out.append([bid_id, pt_str(now), p["sport"], p.get("game", ""), bet, p["ticker"], p["side"], "Kalshi fill",
                    n, price, fee, p.get("fair") or "", "", "Open", pid])
    return out
