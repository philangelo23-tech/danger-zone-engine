"""Daily parlay: the model picks the legs, how many, and the stake.

Rules (kept deliberately strict, because a parlay multiplies any pricing error):
  * Legs must each have positive value after fees (edge >= LEG_MIN_EDGE cents), a liquid
    Kalshi market, and start between 15 minutes and 30 hours from now.
  * At most one leg per game, so legs are close to independent and the fair price is
    just the product of the leg probabilities. (Same-game parlays need correlation
    modelling the engine does not do.)
  * For 2, 3 and 4 legs it computes fair chance, combined price, expected value and a
    quarter-Kelly stake, and keeps the leg count with the best expected bankroll growth.
  * No parlay unless expected value is at least MIN_EV and the stake is at least $1.
The plan is locked when you tick "I bet this" or 30 minutes before the first leg starts,
and the locked plan is logged once as a Model pick so its record is graded too.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from .model import fee_cents
from .today import plain_bet, why_text
from .sheet import PT, pt_str


def _when(v) -> str:
    if isinstance(v, datetime):
        return "'" + v.astimezone(PT).strftime("%a %-I:%M %p")
    return str(v)[:16]


def _pct(x: float) -> str:
    return f"{x * 100:.0f}%"

LEG_MIN_EDGE = 1.0     # cents of value per leg after fees
MIN_EV = 0.03          # parlay must be expected to return at least +3%
MAX_LEGS = 4


def _growth(p: float, cost: float, frac: float) -> float:
    if frac <= 0:
        return 0.0
    b = 1 / cost - 1
    return p * math.log(1 + frac * b) + (1 - p) * math.log(1 - frac)


def eligible_legs(cands: list[dict], now: datetime) -> list[dict]:
    """Best value contract per game among liquid, positive-value contracts starting soon."""
    pool = [c for c in cands
            if c["edge"] >= LEG_MIN_EDGE and c["liquid"] and c["start"]
            and now + timedelta(minutes=15) < c["start"] < now + timedelta(hours=30)]
    best_per_game = {}
    for c in pool:
        g = best_per_game.get(c["game"])
        if not g or c["fair"] / c["ask"] > g["fair"] / g["ask"]:
            best_per_game[c["game"]] = c
    return sorted(best_per_game.values(), key=lambda c: c["fair"] * 100 / c["ask"], reverse=True)


def plan(cands: list[dict], settings: dict, now: datetime) -> dict | None:
    coef = settings["fee_coef"]
    legs = eligible_legs(cands, now)
    bankroll, kelly, mult = settings["bankroll"], settings["kelly"], settings.get("parlay", 0.5)
    cap = min(5.0, (settings.get("max_order") or 10) / 2)
    best = None
    for n in range(2, min(MAX_LEGS, len(legs)) + 1):
        use = legs[:n]
        p = math.prod(c["fair"] for c in use)
        price = math.prod(c["ask"] / 100 for c in use) * 100       # combined price in cents
        cost = (price + fee_cents(price, coef)) / 100
        ev = p / cost - 1
        f_star = max(0.0, (p - cost) / (1 - cost))
        stake = min(bankroll * kelly * mult * f_star, cap)
        g = _growth(p, cost, stake / bankroll if bankroll else 0)
        if ev >= MIN_EV and stake >= 1 and (best is None or g > best["growth"] + 1e-12):
            max_price = math.floor((p / (1 + MIN_EV)) * 100 - fee_cents(price, coef))
            best = {"legs": use, "n": n, "p": p, "price": price, "cost": cost, "ev": ev, "stake": round(stake, 2),
                    "payout": round(stake / cost, 2), "profit": round(stake * ev, 2), "max_price": max_price,
                    "growth": g}
    return best


def to_json(p: dict) -> str:
    keep = {k: v for k, v in p.items() if k not in ("legs", "eligible", "growth")}
    keep["legs"] = [{k: (v.isoformat() if k == "start" and isinstance(v, datetime) else v) for k, v in c.items()}
                    for c in p["legs"]]
    return json.dumps(keep, separators=(",", ":"))


def rows(p: dict | None, now: datetime, locked: bool, checked: bool, eligible: list[dict]) -> tuple[list[list], list[int], int | None]:
    """Parlay tab rows (A:J), header row indexes, and the checkbox row index."""
    W = 10
    blank = [""] * W
    out = [["Parlay of the day", *[""] * (W - 1)],
           [f"Updated {pt_str(now)[5:16]} PT. The model picks the legs, how many, and the stake. "
            "Build it in Kalshi as a combo and only accept a combo price at or below the max.", *[""] * (W - 1)], blank]
    heads, box = [], None
    if not p:
        out.append(["No parlay today. Not enough legs with real value after fees, so the best play is to skip it.",
                    *[""] * (W - 1)])
    else:
        status = "LOCKED (bet placed or first game starting soon)" if locked else "Live: may change until you tick the box or 30 min before the first game"
        heads.append(len(out))
        out.append(["I bet this", "Legs", "Bet", "Pays if it hits", "Win chance", "Price now (c)", "Max combo price (c)",
                    "Expected profit", "Status", ""])
        box = len(out)
        out.append([checked, p["n"], f"${p['stake']:.2f}", f"${p['payout']:.2f}", _pct(p["p"]), round(p["price"], 1),
                    p["max_price"], f"${p['profit']:.2f}", status, ""])
        out.append(blank)
        heads.append(len(out))
        out.append(["#", "Sport", "Starts", "Game", "The bet", "Leg price (c)", "Win chance", "Value (c)", "Why", "Ticker"])
        for i, c in enumerate(p["legs"], 1):
            bet, _ = plain_bet(c["contract"], c["game"])
            out.append([i, c["sport"], _when(c["start"]),
                        c["game"], bet, c["ask"], _pct(c["fair"]), round(c["edge"], 1),
                        why_text(c.get("signals", ""), None, None), c["ticker"]])
    out.append(blank)
    if eligible:
        heads.append(len(out) - 0)
        out.append(["Other legs with value today", *[""] * (W - 1)])
        heads.append(len(out))
        out.append(["", "Sport", "Starts", "Game", "The bet", "Price (c)", "Win chance", "Value (c)", "", "Ticker"])
        for c in eligible:
            bet, _ = plain_bet(c["contract"], c["game"])
            out.append(["", c["sport"], _when(c["start"]), c["game"], bet, c["ask"], _pct(c["fair"]),
                        round(c["edge"], 1), "", c["ticker"]])
    return out, heads, box


def ledger_row(p: dict, pid: str, source: str, now: datetime, coef: float) -> list:
    legs = p["legs"]
    text = "Parlay: " + " + ".join(plain_bet(c["contract"], c["game"])[0] for c in legs)
    price = round(p["price"], 2)
    n = max(1, int(p["stake"] // p["cost"]))
    sports = sorted({c["sport"] for c in legs})
    return [pid, pt_str(now), sports[0] if len(sports) == 1 else "Multi", f"{len(legs)}-leg parlay", text,
            "+".join(c["ticker"] for c in legs), "+".join(c["side"] for c in legs), source, n, price,
            round(n * fee_cents(price, coef) / 100, 2), round(p["p"], 4), "", "Open", pid]
