"""Real NFL margin distributions, so spread rungs respect key numbers (3, 7, 6, 10...).

Source: nflverse games file (every NFL game with its closing spread). From 2015 on (after
the extra-point rule change) each game gives two rows: (team's closing line, team's final
margin). For a rung "team wins by more than k" with the team's book line L and book cover
probability c, the estimate is

    P(margin > k) = P_hist(margin > k | lines near L) + (c - P_hist(margin > -L | lines near L))

i.e. the historical shape around that line, shifted so the book's own line prices exactly
at the book's no-vig cover probability. Falls back to the normal model if the data is
unavailable or too thin.
"""
from __future__ import annotations

import csv
import io
import json
from collections import Counter, defaultdict

import requests

NFLVERSE_GAMES = "https://github.com/nflverse/nfldata/raw/master/data/games.csv"
MIN_SAMPLES = 150


def build_nfl_table(text: str, first_season: int = 2015) -> dict:
    """{line (str, nearest 0.5): {margin (str): count}} from the nflverse games CSV.

    nflverse conventions: result = home_score - away_score; spread_line > 0 means the home
    team was favored by that many points.
    """
    table: dict = defaultdict(Counter)
    for r in csv.DictReader(io.StringIO(text)):
        try:
            if int(r["season"]) < first_season or r["result"] in ("", "NA") or r["spread_line"] in ("", "NA"):
                continue
            result, spread = int(float(r["result"])), float(r["spread_line"])
        except (KeyError, ValueError):
            continue
        for line, margin in ((-spread, result), (spread, -result)):  # home row, away row
            table[f"{round(line * 2) / 2:g}"][str(margin)] += 1
    return {k: dict(v) for k, v in table.items()}


def load_nfl_table(state: dict, now_iso: str, max_age_days: int = 7) -> dict | None:
    cached = state.get("dist:nfl")
    if cached:
        try:
            obj = json.loads(cached)
            if _age_days(obj.get("ts"), now_iso) < max_age_days:
                return obj["t"]
        except (ValueError, KeyError, TypeError):
            pass
    try:
        r = requests.get(NFLVERSE_GAMES, timeout=30)
        r.raise_for_status()
        t = build_nfl_table(r.text)
    except (requests.RequestException, ValueError):
        return None
    if not t:
        return None
    blob = json.dumps({"ts": now_iso, "t": t}, separators=(",", ":"))
    if len(blob) < 45000:
        state["dist:nfl"] = blob
    return t


def _age_days(a: str | None, b: str) -> float:
    from datetime import datetime
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 86400
    except (TypeError, ValueError):
        return 1e9


def _sample(table: dict, line: float) -> Counter:
    for width in (0.5, 1.0, 1.5, 2.0, 3.0):
        c: Counter = Counter()
        x = -width
        while x <= width + 1e-9:
            for m, n in table.get(f"{round((line + x) * 2) / 2:g}", {}).items():
                c[int(m)] += n
            x += 0.5
        if sum(c.values()) >= MIN_SAMPLES:
            return c
    return Counter()


def p_over(c: Counter, k: float) -> float:
    total = sum(c.values())
    return sum(n for m, n in c.items() if m > k) / total if total else float("nan")


def prob_margin_over_empirical(table: dict | None, k: float, line: float, cover_prob: float) -> float | None:
    if not table:
        return None
    c = _sample(table, line)
    if not c:
        return None
    target = cover_prob
    if float(line).is_integer():
        # Books refund pushes on whole-number lines, so their no-vig price excludes the push.
        total = sum(c.values())
        push = c.get(int(-line), 0) / total if total else 0
        target = cover_prob * (1 - push)
    p = p_over(c, k) + (target - p_over(c, -line))
    return min(0.99, max(0.01, p))
