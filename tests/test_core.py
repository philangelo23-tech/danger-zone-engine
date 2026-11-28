import base64
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from dangerzone import kalshi, matching, model, odds, trader


# ---------------------------------------------------------------- model
def test_devig_sums_to_one():
    a, b = model.devig_two_way(-150, 130)
    assert a + b == pytest.approx(1)
    assert a == pytest.approx(0.58, abs=0.01)


def test_spread_rung_at_book_line_returns_book_prob():
    # Book: team -3.5 covers 52%. P(margin > 3.5) must be 52%.
    assert model.prob_margin_over(3.5, -3.5, 0.52, 13.5) == pytest.approx(0.52, abs=1e-9)
    # A bigger margin is less likely.
    assert model.prob_margin_over(7.5, -3.5, 0.52, 13.5) < 0.52


def test_total_rung():
    assert model.prob_total_over(47.5, 47.5, 0.5, 13.5) == pytest.approx(0.5)
    assert model.prob_total_over(44.5, 47.5, 0.5, 13.5) > 0.5


def test_fee_edge_kelly_and_stake():
    # Thanksgiving Chiefs example: 41c price, 45% fair.
    assert model.fee_cents(41) == pytest.approx(1.6933, abs=1e-3)
    assert model.edge_cents(0.45, 41) == pytest.approx(2.307, abs=1e-2)
    usd, n = model.rec_stake(0.45, 41, 1000, 0.25, 0.02)
    assert n == 23 and usd == pytest.approx(9.82, abs=0.01)
    assert model.rec_stake(0.40, 41, 1000, 0.25, 0.02) == (0.0, 0)


def test_cap_and_default_max_price():
    usd, n = model.rec_stake(0.80, 40, 1000, 0.25, 0.02)
    assert usd <= 20
    p = model.default_max_price(0.55, 3)
    assert model.edge_cents(0.55, p) >= 3 > model.edge_cents(0.55, p + 1)


def test_blend_and_adjustment_cap():
    assert model.blend(0.5, 0.6, 0.7) == pytest.approx(0.53)
    assert model.blend(0.5, None, 0.7, adj_pts=20, max_adj=6) == pytest.approx(0.56)
    assert model.grade(7, 3, 3) == "A" and model.grade(4.6, 3, 2) == "B" and model.grade(3.1, 3, 2) == "C"


# ---------------------------------------------------------------- kalshi signing
def test_rsa_signature_verifies():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    msg = "1703123456789GET/trade-api/v2/portfolio/balance"
    sig = base64.b64decode(kalshi.sign(key, msg))
    key.public_key().verify(sig, msg.encode(),
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                            hashes.SHA256())


def test_ed25519_and_headers_strip_query():
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    c = kalshi.KalshiClient(env="DEMO", key_id="abc", private_key_pem=pem)
    h = c._headers("GET", "/portfolio/fills?limit=5")
    msg = h["KALSHI-ACCESS-TIMESTAMP"] + "GET/trade-api/v2/portfolio/fills"
    key.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), msg.encode())


def test_order_body_yes_and_no(monkeypatch):
    c = kalshi.KalshiClient(env="DEMO")
    sent = {}
    monkeypatch.setattr(c, "request", lambda m, p, params=None, json=None, **k: sent.update(json) or {"order_id": "1"})
    c.create_order("T", "YES", 54, 3, "dz-x")
    assert sent["side"] == "bid" and sent["price"] == "0.5400" and sent["count"] == "3.00"
    c.create_order("T", "NO", 30, 2, "dz-y", expiration_ts=1700000000)
    assert sent["side"] == "ask" and sent["price"] == "0.7000" and sent["expiration_time"] == 1700000000
    with pytest.raises(ValueError):
        c.create_order("T", "YES", 0, 1, "dz-z")


def test_client_order_id_is_safe():
    cid = kalshi.new_client_order_id("20261126-KXNFLGAME-26NOV26KCBUF-KC-YES")
    assert cid.startswith("dz-") and len(cid) <= 64


# ---------------------------------------------------------------- odds + matching
RAW = [{
    "id": "e1", "home_team": "Buffalo Bills", "away_team": "Kansas City Chiefs",
    "commence_time": "2026-11-27T01:20:00Z",
    "bookmakers": [
        {"key": "pinnacle", "markets": [
            {"key": "h2h", "outcomes": [{"name": "Buffalo Bills", "price": -150}, {"name": "Kansas City Chiefs", "price": 135}]},
            {"key": "spreads", "outcomes": [{"name": "Buffalo Bills", "price": -110, "point": -2.5},
                                            {"name": "Kansas City Chiefs", "price": -110, "point": 2.5}]},
            {"key": "totals", "outcomes": [{"name": "Over", "price": -105, "point": 47.5},
                                           {"name": "Under", "price": -115, "point": 47.5}]}]},
        {"key": "draftkings", "markets": [
            {"key": "h2h", "outcomes": [{"name": "Buffalo Bills", "price": -153}, {"name": "Kansas City Chiefs", "price": 129}]}]},
    ]}]


def test_summarize():
    s = odds.summarize(RAW)[0]
    assert s["ml"]["Kansas City Chiefs"] == pytest.approx(0.42, abs=0.01)
    assert s["pin"]["Kansas City Chiefs"] > 0.41
    assert s["spread"]["Buffalo Bills"]["line"] == -2.5
    assert s["total"]["line"] == 47.5 and s["total"]["p"] < 0.5


def test_match_nfl_codes_and_spread():
    ev = odds.summarize(RAW)
    mk = {"ticker": "KXNFLGAME-26NOV26KCBUF-KC", "event_ticker": "KXNFLGAME-26NOV26KCBUF", "yes_sub_title": "Kansas City"}
    m = matching.match_market("NFL", "KXNFLGAME", mk, ev)
    assert m and m.team == "Kansas City Chiefs" and m.kind == "Moneyline"
    sp = {"ticker": "KXNFLSPREAD-26NOV26KCBUF-BUF3", "event_ticker": "KXNFLSPREAD-26NOV26KCBUF",
          "yes_sub_title": "Buffalo wins by over 3.5 points", "floor_strike": 3.5, "strike_type": "greater"}
    m2 = matching.match_market("NFL", "KXNFLSPREAD", sp, ev)
    assert m2 and m2.team == "Buffalo Bills" and m2.strike == 3.5
    tot = {"ticker": "KXNFLTOTAL-26NOV26KCBUF-48", "event_ticker": "KXNFLTOTAL-26NOV26KCBUF",
           "yes_sub_title": "Over 48 points", "floor_strike": 48, "strike_type": "greater_or_equal"}
    m3 = matching.match_market("NFL", "KXNFLTOTAL", tot, ev)
    assert m3 and m3.kind == "Total" and m3.strike == 47.5


def test_match_college_by_words_and_refuses_ambiguous():
    ev = [{"id": "c", "home": "Michigan Wolverines", "away": "Ohio State Buckeyes", "start": "2026-11-28T17:00:00Z",
           "ml": {}, "pin": {}, "spread": {}, "total": None}]
    mk = {"ticker": "KXNCAAFGAME-26NOV28OSUMICH-OSU", "event_ticker": "KXNCAAFGAME-26NOV28OSUMICH",
          "title": "Ohio St. at Michigan", "yes_sub_title": "Ohio St."}
    m = matching.match_market("NCAAF", "KXNCAAFGAME", mk, ev)
    assert m and m.team == "Ohio State Buckeyes"
    far = dict(mk, event_ticker="KXNCAAFGAME-26DEC20OSUMICH")
    assert matching.match_market("NCAAF", "KXNCAAFGAME", far, ev) is None


# ---------------------------------------------------------------- trader
NOW = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
SETTINGS = {"mode": "LIVE", "kill": False, "fee_coef": 0.07, "sports": {"NFL": {"min_edge": 3}}}


def pick(**kw):
    p = {"row": 2, "id": "P1", "sport": "NFL", "ticker": "T", "side": "YES", "start": NOW + timedelta(hours=3),
         "action": "Approve", "status": "", "order_id": "", "max_price": None, "default_max": 50, "want_n": None,
         "rec_n": 10}
    p.update(kw)
    return p


class FakeK:
    authenticated = True

    def __init__(self):
        self.placed = []

    def create_order(self, ticker, side, price, n, cid, exp, post_only=False):
        self.placed.append((ticker, side, price, n, cid, exp, post_only))
        return {"order_id": "o1", "fill_count": "0.00", "remaining_count": f"{n}.00"}

    def orders(self, ticker=None, status=None, min_ts=None):
        return []

    def cancel_order(self, oid, ticker=None):
        return {}


def budget(room=100):
    return trader.Budget(0, 0, room, room, 25)


def test_trader_places_within_limits():
    k = FakeK()
    live = {("T", "YES"): {"ask": 45, "fair": 0.52}}
    res = trader.process([pick()], SETTINGS, k, live, NOW, budget())
    assert k.placed and k.placed[0][2] == 45 and k.placed[0][3] == 10
    assert res[0].status.startswith("Resting")


def test_trader_respects_order_cap_price_edge_and_start():
    k = FakeK()
    live = {("T", "YES"): {"ask": 45, "fair": 0.52}}
    trader.process([pick(rec_n=100)], SETTINGS, k, live, NOW, budget())
    assert k.placed[0][3] == 53  # $25 cap / 0.4674 per contract
    k2 = FakeK()
    r = trader.process([pick()], SETTINGS, k2, {("T", "YES"): {"ask": 55, "fair": 0.62}}, NOW, budget())
    assert not k2.placed and r[0].status.startswith("Waiting: price")
    r = trader.process([pick()], SETTINGS, k2, {("T", "YES"): {"ask": 45, "fair": 0.48}}, NOW, budget())
    assert not k2.placed and "edge" in r[0].status
    r = trader.process([pick(start=NOW - timedelta(minutes=1))], SETTINGS, k2, live, NOW, budget())
    assert r[0].status.startswith("Expired")


def test_trader_dry_run_kill_switch_and_off():
    live = {("T", "YES"): {"ask": 45, "fair": 0.52}}
    k = FakeK()
    r = trader.process([pick()], dict(SETTINGS, mode="DRY RUN"), k, live, NOW, budget())
    assert not k.placed and r[0].status.startswith("Dry run")
    r = trader.process([pick()], dict(SETTINGS, kill=True), k, live, NOW, budget())
    assert not k.placed and "kill" in r[0].status
    assert trader.process([pick()], dict(SETTINGS, mode="OFF"), k, live, NOW, budget()) == []
    r = trader.process([pick()], SETTINGS, k, live, NOW, budget(room=0))
    assert not k.placed and r[0].status.startswith("Blocked")


def test_trader_never_double_places_on_conflict():
    class Dup(FakeK):
        def create_order(self, *a, **kw):
            raise kalshi.KalshiError(409, "order_already_exists", "dup")

        def orders(self, ticker=None, status=None, min_ts=None):
            return [{"client_order_id": kalshi.new_client_order_id("P1"), "order_id": "o9", "status": "resting",
                     "fill_count_fp": "2.00", "remaining_count_fp": "8.00", "taker_fill_cost_dollars": "0.90"}]

    r = trader.process([pick()], SETTINGS, Dup(), {("T", "YES"): {"ask": 45, "fair": 0.52}}, NOW, budget())
    assert r[0].order_id == "o9" and r[0].status.startswith("Resting") and r[0].avg == 45.0


def test_college_generic_words_and_wrong_day_do_not_match():
    ev = [{"id": "x", "home": "South Dakota St Jackrabbits", "away": "South Alabama Jaguars",
           "start": "2026-11-28T23:00:00Z", "ml": {}, "pin": {}, "spread": {}, "total": None}]
    mk = {"ticker": "KXNCAAMBGAME-26NOV30MTSTSDAK-SDAK", "event_ticker": "KXNCAAMBGAME-26NOV30MTSTSDAK",
          "title": "Montana St. at South Dakota St.", "yes_sub_title": "South Dakota St."}
    assert matching.match_market("NCAAB", "KXNCAAMBGAME", mk, ev) is None
    same_day = dict(mk, event_ticker="KXNCAAMBGAME-26NOV28MTSTSDAK", ticker="KXNCAAMBGAME-26NOV28MTSTSDAK-SDAK")
    assert matching.match_market("NCAAB", "KXNCAAMBGAME", same_day, ev) is None  # Montana St isn't in this game


def test_late_et_game_matches_its_ticker_date():
    ev = odds.summarize(RAW)  # 01:20 UTC Nov 27 = 8:20 PM ET Nov 26
    mk = {"ticker": "KXNFLGAME-26NOV26KCBUF-KC", "event_ticker": "KXNFLGAME-26NOV26KCBUF"}
    assert matching.match_market("NFL", "KXNFLGAME", mk, ev)
    assert matching.match_market("NFL", "KXNFLGAME", dict(mk, event_ticker="KXNFLGAME-26NOV27KCBUF"), ev) is None


def test_far_ladder_rungs_are_skipped():
    from dangerzone import run
    ev = odds.summarize(RAW)[0]
    cfg = {"margin_sd": 13.5, "total_sd": 13.5}
    near = matching.Match(ev, "Buffalo Bills", "Spread", 2.5)
    far = matching.Match(ev, "Buffalo Bills", "Spread", 7.5)
    assert run.side_probs(near, {}, cfg, {}, "NFL") is not None
    assert run.side_probs(far, {}, cfg, {}, "NFL") is None


def test_trader_posts_maker_limit_orders():
    k = FakeK()
    live = {("T", "YES"): {"ask": 47, "bid": 44, "post": 45, "fair": 0.52}}
    res = trader.process([pick()], dict(SETTINGS, maker_fee_coef=0.0175), k, live, NOW, budget())
    assert k.placed[0][2] == 45 and k.placed[0][6] is True and res[0].status.startswith("Resting")


def test_maker_price_rules():
    assert model.maker_price(44, 47) == 45
    assert model.maker_price(46, 47) == 46   # 1c spread: join the bid instead of crossing
    assert model.maker_price(None, 47) == 47


def test_empirical_nfl_margins_respect_key_numbers():
    from dangerzone import dist
    rows = ["season,result,spread_line"]
    import random
    random.seed(1)
    for i in range(3000):  # home favored by 3; margins cluster on 3 and 7
        m = random.choice([3, 3, 3, 7, 7, -3, 10, 1, 4, 6, -7, 14, 0 + random.randint(-20, 20)])
        rows.append(f"2020,{m},3")
    t = dist.build_nfl_table("\n".join(rows))
    assert "-3" in t and "3" in t
    c = dist._sample(t, -3.0)
    # "home wins by more than 2.5" and "more than 3.5" differ by the whole mass at exactly 3
    jump = dist.p_over(c, 2.5) - dist.p_over(c, 3.5)
    assert jump > 0.15
    # Book: home -3 at a no-vig 50% (pushes refunded). Winning by 3+ (k=2.5) includes the push mass.
    p35 = dist.prob_margin_over_empirical(t, 3.5, -3.0, 0.50)
    p25 = dist.prob_margin_over_empirical(t, 2.5, -3.0, 0.50)
    assert p35 < 0.5 and p25 - p35 > 0.15


def test_wind_shift():
    from dangerzone import weather
    assert weather.total_shift("NFL", 5) == 0
    assert weather.total_shift("NFL", 16) == -2.0
    assert weather.total_shift("NFL", 40) == -3.5
    assert weather.total_shift("NBA", 30) == 0
    assert model.prob_total_over(44.5, 44.5, 0.5, 13.5, shift=-2) < 0.5


def test_sharp_move_uses_book_lines_not_model_output():
    from dangerzone import run
    ev = {"id": "e9", "start": "2026-11-29T18:00:00Z", "ml": {"A": 0.40}}
    m = matching.Match(ev, "A", "Moneyline", None)
    st = {}
    assert run.sharp_moved(st, m, {}, "YES") is False      # first sighting just records
    ev["ml"]["A"] = 0.44
    assert run.sharp_moved(st, m, {}, "YES") is True
    assert run.sharp_moved(st, m, {}, "NO") is False
    sp = matching.Match(ev, "A", "Spread", 3.5)
    assert run.sharp_moved(st, sp, {"line_num": -3.0}, "YES") is False
    assert run.sharp_moved(st, sp, {"line_num": -4.5}, "YES") is True   # A went from -3 to -4.5
    tot = matching.Match(ev, None, "Total", 44.5)
    run.sharp_moved(st, tot, {"line_num": 44.0}, "YES")
    assert run.sharp_moved(st, tot, {"line_num": 42.5}, "NO") is True
