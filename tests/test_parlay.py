from datetime import datetime, timedelta, timezone

from dangerzone import parlay

NOW = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)
S = {"fee_coef": 0.07, "bankroll": 1000, "kelly": 0.25, "parlay": 0.5, "max_order": 10}


def leg(game, ask, fair, edge=None, hours=4, liquid=True):
    from dangerzone.model import edge_cents
    return {"sport": "NFL", "game": game, "start": NOW + timedelta(hours=hours), "contract": "B to win",
            "ticker": "T-" + game, "side": "YES", "ask": ask, "bid": ask - 1, "fair": fair,
            "edge": edge if edge is not None else edge_cents(fair, ask), "liquid": liquid, "signals": "pinnacle_edge"}


def test_no_parlay_without_value():
    assert parlay.plan([leg("a", 50, 0.5), leg("b", 40, 0.4)], S, NOW) is None


def test_builds_from_value_legs_one_per_game_and_caps_stake():
    cands = [leg("g1", 40, 0.47), leg("g1", 30, 0.36), leg("g2", 45, 0.52), leg("g3", 55, 0.61),
             leg("g4", 50, 0.53, liquid=False), leg("g5", 50, 0.56, hours=40)]
    p = parlay.plan(cands, S, NOW)
    assert p and 2 <= p["n"] <= 3
    games = [c["game"] for c in p["legs"]]
    assert len(set(games)) == len(games) and "g4" not in games and "g5" not in games
    assert 1 <= p["stake"] <= 5 and p["ev"] >= 0.03
    assert p["max_price"] >= p["price"] - 1
    rows, heads, box = parlay.rows(p, NOW, False, False, [])
    assert rows[box][1] == p["n"] and rows[box][2] == f"${p['stake']:.2f}"


def test_lock_roundtrip_and_ledger():
    import json
    p = parlay.plan([leg("g1", 40, 0.47), leg("g2", 45, 0.52), leg("g3", 55, 0.61)], S, NOW)
    back = json.loads(parlay.to_json(p))
    assert back["legs"][0]["start"].endswith("+00:00")
    row = parlay.ledger_row(p, "PARLAY-20261128-me", "Kalshi fill", NOW, 0.07)
    assert row[4].startswith("Parlay: ") and "+" in row[5] and row[7] == "Kalshi fill"
