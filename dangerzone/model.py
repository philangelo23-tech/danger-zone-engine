"""Pricing math: no-vig probabilities, ladder rungs, fees, Kelly sizing, grades."""
from __future__ import annotations

import math
from statistics import NormalDist, median

N = NormalDist()


def american_to_decimal(odds: float) -> float:
    odds = float(odds)
    return 1 + (odds / 100 if odds > 0 else 100 / -odds)


def implied(odds: float) -> float:
    return 1 / american_to_decimal(odds)


def devig_two_way(odds_a: float, odds_b: float) -> tuple[float, float]:
    """Multiplicative vig removal: returns (p_a, p_b) summing to 1."""
    a, b = implied(odds_a), implied(odds_b)
    s = a + b
    return a / s, b / s


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def prob_margin_over(k: float, line: float, cover_prob: float, sd: float) -> float:
    """P(team's margin > k) given its spread `line` (e.g. -3.5) priced at no-vig `cover_prob`.

    Margin ~ Normal(mu, sd). The book says P(margin > -line) = cover_prob, so
    mu = -line + sd * z(cover_prob).
    """
    cover_prob = clamp(cover_prob, 0.01, 0.99)
    mu = -line + sd * N.inv_cdf(cover_prob)
    return 1 - N.cdf((k - mu) / sd)


def prob_total_over(t: float, line: float, over_prob: float, sd: float, shift: float = 0.0) -> float:
    """shift moves the expected total (e.g. -2 points for strong wind)."""
    over_prob = clamp(over_prob, 0.01, 0.99)
    mu = line + sd * N.inv_cdf(over_prob) + shift
    return 1 - N.cdf((t - mu) / sd)


def fee_cents(price_cents: float, coef: float = 0.07) -> float:
    """Approximate taker fee per contract, in cents: coef * P * (1 - P) * 100."""
    p = price_cents / 100
    return coef * p * (1 - p) * 100


def maker_price(bid: float | None, ask: float | None) -> float | None:
    """Where to post a limit order: one cent above the bid, unless that would hit the ask."""
    if ask is None:
        return None
    if bid is None or bid < 1:
        return ask
    return bid + 1 if bid + 1 < ask else bid


def cost_cents(price_cents: float, coef: float = 0.07) -> float:
    return price_cents + fee_cents(price_cents, coef)


def edge_cents(fair: float, price_cents: float, coef: float = 0.07) -> float:
    """fair is a probability 0-1."""
    return fair * 100 - cost_cents(price_cents, coef)


def kelly_fraction(fair: float, price_cents: float, coef: float = 0.07) -> float:
    c = cost_cents(price_cents, coef)
    e = fair * 100 - c
    return max(0.0, e / (100 - c)) if c < 100 else 0.0


def rec_stake(fair: float, price_cents: float, bankroll: float, kelly_mult: float, cap_pct: float,
              coef: float = 0.07, parlay_mult: float = 1.0) -> tuple[float, int]:
    """Returns (dollars, contracts) rounded down to whole contracts."""
    k = kelly_fraction(fair, price_cents, coef) * parlay_mult
    stake = min(bankroll * kelly_mult * k, bankroll * cap_pct)
    c = cost_cents(price_cents, coef) / 100
    n = int(stake // c) if c > 0 else 0
    return round(n * c, 2), n


def default_max_price(fair: float, min_edge: float, coef: float = 0.07) -> int:
    """Highest whole-cent price that still clears the minimum edge after fees."""
    for p in range(99, 0, -1):
        if edge_cents(fair, p, coef) >= min_edge:
            return p
    return 0


def blend(books: float | None, ratings: float | None, w_market: float, adj_pts: float = 0.0,
          max_adj: float = 6.0) -> float | None:
    if books is None and ratings is None:
        return None
    if books is None:
        base = ratings
    elif ratings is None:
        base = books
    else:
        base = w_market * books + (1 - w_market) * ratings
    return clamp(base + clamp(adj_pts, -max_adj, max_adj) / 100, 0.005, 0.995)


def grade(edge: float, min_edge: float, n_signals: int) -> str:
    if edge >= 2 * min_edge and n_signals >= 3:
        return "A"
    if edge >= 1.5 * min_edge:
        return "B"
    return "C"


def consensus(probs: list[float]) -> float | None:
    probs = [p for p in probs if p is not None and not math.isnan(p)]
    return median(probs) if probs else None
