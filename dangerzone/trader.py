"""Turns approved rows on the Picks tab into Kalshi limit orders, inside hard limits.

Nothing is placed unless ALL of these hold at the moment of placing:
  * Settings: Trading mode = LIVE, kill switch off, API key present for the chosen exchange
  * the row's Action is "Approve" and the game has not started
  * the current ask is at or below the row's max price (or the default max price)
  * the edge at the current ask, after fees, still clears the sport's minimum
  * the order cost fits under Max order size, Max spend per day and Max open exposure
Orders are good-till-canceled limit orders that expire at the scheduled start, with a
client_order_id derived from the pick, so the same pick can never be placed twice.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime

from .kalshi import KalshiClient, KalshiError, cents, new_client_order_id, num
from .model import cost_cents, edge_cents

FINAL = ("Filled", "Canceled", "Expired", "Skipped")


@dataclass
class Budget:
    spent_today: float
    exposure: float
    max_daily: float
    max_exposure: float
    max_order: float

    def room(self) -> float:
        return max(0.0, min(self.max_order, self.max_daily - self.spent_today, self.max_exposure - self.exposure))

    def use(self, dollars: float):
        self.spent_today += dollars
        self.exposure += dollars


@dataclass
class Result:
    row: int
    status: str
    order_id: str = ""
    filled: float | None = None
    avg: float | None = None
    notes: list[str] = field(default_factory=list)


def _order_view(o: dict) -> tuple[str, float, float | None, float]:
    """(status, filled, avg fill cents for the outcome side, remaining)."""
    filled = num(o.get("fill_count_fp"))
    remaining = num(o.get("remaining_count_fp"))
    cost = num(o.get("taker_fill_cost_dollars")) + num(o.get("maker_fill_cost_dollars"))
    avg = round(cost / filled * 100, 2) if filled else None
    return str(o.get("status", "")), filled, avg, remaining


def reconcile(k: KalshiClient, pick: dict) -> dict | None:
    """Find our order for this pick by client_order_id (used after 409/5xx or to poll status)."""
    cid = new_client_order_id(pick["id"])
    try:
        for o in k.orders(ticker=pick["ticker"]):
            if o.get("client_order_id") == cid or (pick.get("order_id") and o.get("order_id") == pick["order_id"]):
                return o
    except KalshiError:
        return None
    return None


def describe(o: dict) -> Result:
    status, filled, avg, remaining = _order_view(o)
    if status == "executed" or (filled and not remaining):
        s = f"Filled {filled:g}"
    elif status == "resting":
        s = f"Resting: {filled:g} filled, {remaining:g} open"
    elif status == "canceled":
        s = f"Canceled ({filled:g} filled)" if filled else "Canceled"
    else:
        s = status or "Unknown"
    return Result(row=0, status=s, order_id=o.get("order_id", ""), filled=filled, avg=avg)


def process(picks: list[dict], settings: dict, k: KalshiClient | None, live: dict, now: datetime,
            budget: Budget) -> list[Result]:
    out: list[Result] = []
    mode, kill = settings["mode"], settings["kill"]
    coef = settings["fee_coef"]

    for p in picks:
        st = p["status"]
        action = p["action"]
        r = None

        # Kill switch: cancel anything we have resting, stop.
        if kill and k and k.authenticated and st.startswith("Resting") and p["order_id"]:
            try:
                k.cancel_order(p["order_id"], p["ticker"])
                r = Result(p["row"], "Canceled: kill switch", p["order_id"])
            except KalshiError as e:
                r = Result(p["row"], f"Cancel failed: {e.code}", p["order_id"])
            out.append(r)
            continue

        # Poll orders we already placed (or whose outcome was unknown).
        if k and k.authenticated and (st.startswith("Resting") or st.startswith("Unknown") or st.startswith("Placed")):
            o = reconcile(k, p)
            if o:
                r = describe(o)
                r.row = p["row"]
                if action == "Cancel" and r.status.startswith("Resting"):
                    try:
                        k.cancel_order(r.order_id, p["ticker"])
                        r.status = f"Canceled ({r.filled:g} filled)" if r.filled else "Canceled"
                    except KalshiError as e:
                        r.notes.append(f"cancel failed {e.code}")
                out.append(r)
            continue

        if action != "Approve" or st.startswith(FINAL):
            if action == "Skip" and not st:
                out.append(Result(p["row"], "Skipped"))
            continue

        if mode == "OFF":
            continue
        if kill:
            out.append(Result(p["row"], "Waiting: kill switch is on"))
            continue
        if p["start"] and now >= p["start"]:
            out.append(Result(p["row"], "Expired: game started"))
            continue

        cur = live.get((p["ticker"], p["side"]))
        if not cur:
            out.append(Result(p["row"], "Waiting: no current price for this contract"))
            continue
        ask, fair = cur["ask"], cur["fair"]
        # Post a maker limit order one cent above the bid (lower fee, no spread paid).
        post = cur.get("post") or ask
        mcoef = settings.get("maker_fee_coef", 0.0175)
        min_edge = settings["sports"].get(p["sport"], {}).get("min_edge", 99)
        max_price = p["max_price"] or p["default_max"] or 0
        if post is None or post > max_price:
            out.append(Result(p["row"], f"Waiting: price {post:g}c is above max {max_price:g}c" if post else "Waiting: no price"))
            continue
        maker = post < ask
        e = edge_cents(fair, post, mcoef if maker else coef)
        if e < min_edge:
            out.append(Result(p["row"], f"Waiting: edge now {e:.1f}c, below {min_edge:g}c"))
            continue

        want = int(p["want_n"] or p["rec_n"] or 0)
        unit = cost_cents(post, mcoef if maker else coef) / 100
        afford = int(math.floor(budget.room() / unit)) if unit > 0 else 0
        n = min(want, afford)
        if n < 1:
            out.append(Result(p["row"], "Blocked: over a daily, exposure or order-size limit" if want else "Blocked: zero contracts"))
            continue

        if mode == "DRY RUN" or not (k and k.authenticated):
            why = "Dry run" if mode == "DRY RUN" else "Dry run (no API key)"
            how = "post a limit order" if maker else "buy"
            out.append(Result(p["row"], f"{why}: would {how} {n} {p['side']} at {post:g}c (edge {e:.1f}c)"))
            continue

        exp_ts = int(p["start"].timestamp()) if p["start"] else None
        try:
            resp = k.create_order(p["ticker"], p["side"], post, n, new_client_order_id(p["id"]), exp_ts, post_only=maker)
            filled = num(resp.get("fill_count"))
            avg = cents(resp.get("average_fill_price"))
            status = f"Filled {filled:g}" if filled >= n else (f"Resting: {filled:g} filled, {num(resp.get('remaining_count')):g} open")
            budget.use(n * unit)
            out.append(Result(p["row"], status, resp.get("order_id", ""), filled, avg))
        except KalshiError as e:
            if e.code == "order_already_exists" or e.status >= 500 or e.status in (0, 408):
                o = reconcile(k, p)
                if o:
                    r = describe(o)
                    r.row = p["row"]
                    out.append(r)
                else:
                    out.append(Result(p["row"], f"Unknown: {e.code}; checking next run"))
            elif e.code in ("insufficient_balance", "market_inactive", "trading_is_paused", "exchange_is_paused"):
                out.append(Result(p["row"], f"Waiting: {e.code}"))
            else:
                out.append(Result(p["row"], f"Blocked: {e.code} {e.message[:60]}"))
    return out
