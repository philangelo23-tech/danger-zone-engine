from datetime import datetime, timedelta, timezone

from dangerzone import today

NOW = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)
SETTINGS = {"fee_coef": 0.07, "max_order": 10, "sports": {"NFL": {"min_edge": 3}, "NCAAF": {"min_edge": 4}}}


def test_plain_bet_wording():
    g = "Washington Commanders @ Arizona Cardinals"
    assert today.plain_bet("Arizona Cardinals to win", g) == ("Arizona Cardinals to win", "Winner")
    assert today.plain_bet("NOT Washington Commanders to win", g)[0] == "Arizona Cardinals to win"
    assert today.plain_bet("Washington Commanders wins by more than 7.5", g)[0] == "Washington Commanders -7.5 (wins by 8+)"
    assert today.plain_bet("NOT Washington Commanders wins by more than 2.5", g)[0].startswith("Arizona Cardinals +2.5")
    assert today.plain_bet("NOT Total over 44.5", g) == ("Under 44.5 total points", "Total")


def pick(pid, sport, hours, **kw):
    p = {"id": pid, "sport": sport, "start": NOW + timedelta(hours=hours), "game": "A @ B", "contract": "B to win",
         "ticker": "T" + pid, "side": "YES", "price": 40, "fair": 0.47, "edge": 5.3, "grade": "B",
         "signals": "pinnacle_edge, injury_news", "notes": "", "max_price": None}
    p.update(kw)
    return p


def test_build_groups_by_sport_and_keeps_checks():
    picks = [pick("1", "NFL", 30), pick("2", "NCAAF", 3), pick("3", "NCAAF", 2), pick("old", "NFL", -10)]
    rows, heads, boxes = today.build(picks, {}, SETTINGS, NOW, {"2": {"checked": True}})
    titles = [rows[i][0] for i in heads if rows[i][0] != "I bet this"]
    assert titles[0] == "Today's picks" and titles[1].startswith("NFL") and titles[2].startswith("College football")
    ids = [rows[i][13] for i in boxes]
    assert ids == ["1", "3", "2"] and "old" not in ids
    assert rows[boxes[2]][0] is True and rows[boxes[1]][0] is False
    assert "Pinnacle" in rows[boxes[0]][11] and rows[boxes[0]][12] == 24


def test_ledger_rows_only_new_ticks():
    picks = {"1": pick("1", "NFL", 5), "2": pick("2", "NFL", 5)}
    out = today.ledger_rows({"1": {"checked": True, "price": 42, "contracts": None}, "2": {"checked": False}},
                            picks, set(), SETTINGS, NOW)
    assert len(out) == 1 and out[0][0] == "1-me" and out[0][7] == "Kalshi fill" and out[0][9] == 42 and out[0][8] == 22
    assert today.ledger_rows({"1": {"checked": True}}, picks, {"1-me"}, SETTINGS, NOW) == []
