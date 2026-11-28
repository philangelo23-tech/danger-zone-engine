"""Danger Zone engine entry point.

  python -m dangerzone.run refresh     # one full cycle (what GitHub Actions runs every 15 min)
  python -m dangerzone.run discover    # list Kalshi sports series into the State tab
  python -m dangerzone.run check       # verify keys and sheet access, change nothing else

Environment: SHEET_ID, GOOGLE_SERVICE_ACCOUNT_JSON, ODDS_API_KEY,
KALSHI_KEY_ID / KALSHI_PRIVATE_KEY (production), KALSHI_DEMO_KEY_ID / KALSHI_DEMO_PRIVATE_KEY (demo).
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

from . import dist, espn, odds, weather
from .kalshi import KalshiClient, KalshiError, cents, num
from .matching import match_market
from .model import blend, edge_cents, fee_cents, grade, maker_price, prob_margin_over, prob_total_over, rec_stake
from .sheet import PT, Sheet, pt_str
from .trader import Budget, process
from . import today as today_view
from . import parlay as parlay_mod

ODDS_MAX_AGE_MIN = int(os.environ.get("ODDS_MAX_AGE_MIN", "30"))
ODDS_NEAR_GAME_MIN = int(os.environ.get("ODDS_NEAR_GAME_MIN", "10"))
HORIZON_H = int(os.environ.get("HORIZON_HOURS", "48"))
RATING_MAX_GAP = float(os.environ.get("RATING_MAX_GAP", "0.12"))
KEY_POSITIONS = {"NFL": {"QB"}, "NCAAF": {"QB"}}
# Only price ladder rungs close to the sportsbook line. Far rungs depend on the shape of the margin
# distribution (NFL key numbers 3 and 7), which a normal curve gets wrong, so their "edges" are not real.
SPREAD_WINDOW = {"NFL": 1.0, "NCAAF": 1.5, "NBA": 2.0, "NCAAB": 2.0, "MLB": 0.5}
TOTAL_WINDOW = {"NFL": 2.0, "NCAAF": 3.0, "NBA": 4.0, "NCAAB": 4.0, "MLB": 1.0}
MIN_DEPTH = int(os.environ.get("MIN_DEPTH", "10"))
LONGSHOT_MAX = 10      # contracts at 10c or less lose >60% on Kalshi (Burgi, Deng & Whelan 2025): never flag them
NFL_EMPIRICAL_WINDOW = 7.0  # with real NFL margin data, price rungs up to 7 points from the book line


def log(*a):
    print(datetime.now(PT).strftime("%H:%M:%S"), *a, flush=True)


def kalshi_from_env(env: str) -> KalshiClient:
    if env == "PRODUCTION":
        kid, pem = os.environ.get("KALSHI_KEY_ID"), os.environ.get("KALSHI_PRIVATE_KEY")
    else:
        kid, pem = os.environ.get("KALSHI_DEMO_KEY_ID"), os.environ.get("KALSHI_DEMO_PRIVATE_KEY")
    return KalshiClient(env=env, key_id=kid or None, private_key_pem=pem or None)


def parse_iso(s) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


# --------------------------------------------------------------------------- pricing
def side_probs(m, settings: dict, sport_cfg: dict, ratings: dict, sport: str = "", ctx: dict | None = None) -> dict | None:
    """Books, ratings and fair probability for the YES outcome of a matched market."""
    ev, team = m.event, m.team
    ctx = ctx or {}
    books = pin = rat = None
    line_txt = ""
    line_num = None
    wx = 0.0
    if m.kind == "Moneyline":
        books = ev["ml"].get(team)
        pin = ev["pin"].get(team)
        rat = ratings.get(team)
        if rat is not None and books is not None and abs(rat - books) > RATING_MAX_GAP:
            rat = None  # a rating this far from the market is usually stale (QB change, injuries): ignore it
        line_txt = "ML"
    elif m.kind == "Spread":
        opp = ev["away"] if team == ev["home"] else ev["home"]
        sp = ev["spread"].get(team)
        if sp:
            line, p = sp["line"], sp["p"]
        elif ev["spread"].get(opp):
            line, p = -ev["spread"][opp]["line"], 1 - ev["spread"][opp]["p"]
        else:
            return None
        far = abs(m.strike + line)
        emp = None
        if sport == "NFL" and far <= NFL_EMPIRICAL_WINDOW:
            emp = dist.prob_margin_over_empirical(ctx.get("nfl_table"), m.strike, line, p)
        if emp is not None:
            books = emp
        elif far <= SPREAD_WINDOW.get(sport, 1.0):
            books = prob_margin_over(m.strike, line, p, sport_cfg["margin_sd"])
        else:
            return None
        line_txt, line_num = f"{line:+g}", line
    else:
        t = ev.get("total")
        if not t or abs(m.strike - t["line"]) > TOTAL_WINDOW.get(sport, 2.0):
            return None
        wx = (ctx.get("wx") or {}).get((ev["home"], ev["away"]), 0.0)
        books = prob_total_over(m.strike, t["line"], t["p"], sport_cfg["total_sd"], shift=wx)
        line_txt, line_num = f"{t['line']:g}", t["line"]
    if books is None:
        return None
    return {"books": books, "pin": pin, "ratings": rat, "line": line_txt, "line_num": line_num, "wx": wx}


def sharp_moved(state: dict, m, probs: dict, side: str) -> bool:
    ev = m.event
    if m.kind == "Moneyline":
        key, cur, need = f"open:ml:{ev['id']}:{m.team}", ev["ml"].get(m.team), 0.03
    elif m.kind == "Spread":
        # a more negative line = this team more favored; store as expected margin (-line)
        key = f"open:sp:{ev['id']}:{m.team}"
        cur, need = (None if probs.get("line_num") is None else -probs["line_num"]), 1.0
    else:
        key, cur, need = f"open:tot:{ev['id']}", probs.get("line_num"), 1.0
    if cur is None:
        return False
    if key not in state:
        state[key] = json.dumps({"v": round(cur, 4), "s": ev["start"]})
        return False
    try:
        opened = json.loads(state[key])["v"]
    except (ValueError, KeyError, TypeError):
        state[key] = json.dumps({"v": round(cur, 4), "s": ev["start"]})
        return False
    move = cur - opened
    return (move if side == "YES" else -move) >= need


def contract_text(m, market: dict) -> str:
    if m.kind == "Moneyline":
        return f"{m.team} to win"
    if m.kind == "Spread":
        return f"{m.team} wins by more than {m.strike:g}"
    return f"Total over {m.strike:g}"


# --------------------------------------------------------------------------- data gathering
def get_odds(sport: str, cfg: dict, state: dict, now: datetime, soonest: datetime | None, api_key: str,
             credits: list) -> list[dict]:
    key_c, key_t = f"odds:{sport}", f"odds_ts:{sport}"
    cached, ts = state.get(key_c), parse_iso(state.get(key_t, ""))
    age = (now - ts).total_seconds() / 60 if ts else 1e9
    near = soonest is not None and (soonest - now) <= timedelta(hours=2)
    if cached and (age < ODDS_NEAR_GAME_MIN or (age < ODDS_MAX_AGE_MIN and not near)):
        try:
            return json.loads(cached)
        except ValueError:
            pass
    if not api_key or not cfg.get("odds_key"):
        return json.loads(cached) if cached else []
    raw, left = odds.fetch(cfg["odds_key"], api_key)
    if left is not None:
        credits.append(left)
    horizon = now + timedelta(hours=HORIZON_H)
    summary = [e for e in odds.summarize(raw) if (s := parse_iso(e.get("start"))) and now < s < horizon]
    blob = json.dumps(summary, separators=(",", ":"))
    if len(blob) < 45000:  # a sheet cell holds 50,000 characters
        state[key_c] = blob
        state[key_t] = now.isoformat()
    return summary


def get_ratings(sport: str, events: list[dict], state: dict, now: datetime, news_rows: list,
                injuries: dict, wx_out: dict | None = None) -> dict:
    """team name -> ESPN win probability, plus injury lists keyed by team."""
    out: dict = {}
    games = []
    for d in (now, now + timedelta(days=1)):
        games += espn.scoreboard(sport, d)
    wanted = {(e["home"], e["away"]) for e in events}
    fetched = 0
    for g in games:
        if (g["home"], g["away"]) not in wanted or g.get("status") not in (None, "pre"):
            continue
        ck = f"espn:{g['id']}"
        cached = state.get(ck)
        data = None
        if cached:
            try:
                data = json.loads(cached)
                if (now - parse_iso(data["ts"])).total_seconds() > 3600:
                    data = None
            except (ValueError, KeyError, TypeError):
                data = None
        if data is None and fetched < 30:
            s = espn.summary(sport, g["id"])
            fetched += 1
            data = {"ts": now.isoformat(), "home_p": s["home_p"], "away_p": s["away_p"], "venue": s.get("venue") or {},
                    "inj": [i for i in s["injuries"] if str(i.get("status", "")).lower() in ("out", "doubtful")][:40]}
            kick = parse_iso(g.get("start") or "")
            ven = data["venue"]
            if (sport in weather.FOOTBALL and kick and ven.get("indoor") is False and ven.get("city")
                    and kick - now < timedelta(days=4)):
                data["wind"] = weather.kickoff_wind(ven["city"], ven.get("state") or "", kick)
            state[ck] = json.dumps(data, separators=(",", ":"))
        if not data:
            continue
        if wx_out is not None and data.get("wind") is not None:
            wx_out[(g["home"], g["away"])] = weather.total_shift(sport, data["wind"])
            state[f"wind:{g['home']}:{g['away']}"] = f"{data['wind']:.0f}"
        if data.get("home_p") is not None:
            out[g["home"]] = data["home_p"]
        if data.get("away_p") is not None:
            out[g["away"]] = data["away_p"]
        for i in data.get("inj", []):
            injuries.setdefault(i.get("team"), []).append(i)
            when = parse_iso(i.get("date") or "")
            if when and now - when < timedelta(hours=48):
                news_rows.append([pt_str(when), sport, i.get("team"), f"{g['away']} @ {g['home']}", "Injury",
                                  f"{i.get('player')} ({i.get('position') or ''}) {i.get('detail') or ''}".strip(),
                                  i.get("status"), "ESPN"])
    return out


# --------------------------------------------------------------------------- main cycle
def refresh(sheet: Sheet):
    t0 = time.time()
    now = datetime.now(timezone.utc)
    settings = sheet.settings()
    state = sheet.load_state()
    overrides = sheet.overrides()
    k = kalshi_from_env(settings["env"])          # account + orders (DEMO or PRODUCTION)
    data = KalshiClient(env="PRODUCTION")         # prices always from the real exchange (public data)
    odds_key = os.environ.get("ODDS_API_KEY", "")
    coef, wm, max_adj = settings["fee_coef"], settings["w_market"], settings["max_adj"]
    weights = settings["signals"]
    credits: list = []
    errors: list[str] = []
    rows, live, picks_to_add, bets_to_add, history = [], {}, [], [], []
    news_rows: list = []
    injuries: dict = {}
    all_cands: list[dict] = []
    ctx = {"nfl_table": dist.load_nfl_table(state, now.isoformat()) if "NFL" in settings["sports"] else None,
           "wx": {}}
    mcoef = settings.get("maker_fee_coef", 0.0175)
    scanned = unmatched = 0
    existing_picks = sheet.picks()
    picked_today = {p["id"] for p in existing_picks}
    today = now.astimezone(PT).strftime("%Y%m%d")

    for sport, cfg in settings["sports"].items():
        markets = []
        for st in cfg["series"]:
            try:
                for mk in data.open_markets(st):
                    markets.append((st, mk))
            except KalshiError as e:
                state[f"series_error:{st}"] = f"{e.status} {e.code}"
        if not markets:
            continue
        closes = [parse_iso(mk.get("close_time") or mk.get("expected_expiration_time") or "") for _, mk in markets]
        soonest = min([c for c in closes if c and c > now], default=None)
        try:
            events = get_odds(sport, cfg, state, now, soonest, odds_key, credits)
        except Exception as e:  # noqa: BLE001 - keep the cycle alive
            errors.append(f"odds {sport}: {e}")
            events = []
        events = [e for e in events if (s := parse_iso(e.get("start"))) and now < s < now + timedelta(hours=HORIZON_H)]
        if not events:
            continue
        ratings = get_ratings(sport, events, state, now, news_rows, injuries, ctx["wx"])
        try:
            for a in espn.news(sport, 8):
                news_rows.append([pt_str(parse_iso(a["time"])), sport, "", "", "News", a["headline"], "", a["url"]])
        except Exception:  # noqa: BLE001
            pass

        for st, mk in markets:
            scanned += 1
            m = match_market(sport, st, mk, events)
            if not m:
                unmatched += 1
                continue
            probs = side_probs(m, settings, cfg, ratings, sport, ctx)
            if not probs:
                continue
            start = parse_iso(m.event["start"])
            ticker = mk.get("ticker")
            ya, yb = cents(mk.get("yes_ask_dollars")), cents(mk.get("yes_bid_dollars"))
            na, nb = cents(mk.get("no_ask_dollars")), cents(mk.get("no_bid_dollars"))
            na = na if na is not None else (100 - yb if yb else None)
            nb = nb if nb is not None else (100 - ya if ya else None)
            cands = []
            for side, ask, bid, depth in (("YES", ya, yb, num(mk.get("yes_ask_size_fp"))),
                                          ("NO", na, nb, num(mk.get("yes_bid_size_fp")))):
                if ask is None or not (1 <= ask <= 99) or ask <= LONGSHOT_MAX:
                    continue
                flip = (lambda p: None if p is None else 1 - p) if side == "NO" else (lambda p: p)
                books_s, rat_s, pin_s = flip(probs["books"]), flip(probs["ratings"]), flip(probs["pin"])
                adj = overrides.get((ticker, side), 0.0)
                fair = blend(books_s, rat_s, wm, adj, max_adj)
                e = edge_cents(fair, ask, coef)
                cands.append((e, side, ask, bid, depth, books_s, rat_s, pin_s, adj, fair))
            if not cands:
                continue
            for c in cands:  # remember the latest pre-game prices of both sides for closing-line value
                state[f"last:{ticker}:{c[1]}"] = f"{c[2]:g}"
                sharp = c[7] if c[7] is not None else c[5]  # Pinnacle if we have it, else book consensus
                state[f"pin:{ticker}:{c[1]}"] = f"{sharp:.4f}"
            state[f"start:{ticker}"] = m.event["start"]
            e, side, ask, bid, depth, books_s, rat_s, pin_s, adj, fair = max(cands)

            # signals
            # Sharp move = the SPORTSBOOK market moved toward this side since the engine first saw
            # the game (moneyline probability +3 pts, or spread/total line 1+ point). Tracked per
            # game on the books' own numbers, so changes to our model can't fake a move.
            sig = []
            if sharp_moved(state, m, probs, side):
                sig.append("sharp_move")
            if rat_s is not None and rat_s * 100 - ask >= 3:
                sig.append("power_rating")
            min_edge = cfg["min_edge"]
            if pin_s is not None and edge_cents(pin_s, ask, coef) >= min_edge:
                sig.append("pinnacle_edge")
            if m.kind == "Moneyline" and m.event.get("ml_n", 0) >= 5 and (m.event["ml_spread"].get(m.team) or 1) <= 0.02:
                sig.append("consensus_tight")
            if m.team:
                other = m.event["away"] if m.team == m.event["home"] else m.event["home"]
                opp = other if side == "YES" else m.team  # the team this contract bets against
                if KEY_POSITIONS.get(sport) and espn.recent_outs(injuries.get(opp, []), opp,
                                                                 positions=KEY_POSITIONS[sport]):
                    sig.append("injury_news")
            if m.kind == "Total" and probs.get("wx", 0) <= -1 and side == "NO":
                sig.append("weather")
            if adj:
                sig.append("analyst")
            n_sig = sum(1 for s_ in sig if weights.get(s_, 0) > 0)
            game = f"{m.event['away']} @ {m.event['home']}"
            text = contract_text(m, mk) if side == "YES" else "NOT " + contract_text(m, mk)
            row = [pt_str(now), sport, pt_str(start), game, m.kind, text, ticker, side, ask, bid, depth,
                   round(books_s, 4), "" if rat_s is None else round(rat_s, 4), adj or "", ", ".join(sig), n_sig]
            rows.append((e, row))
            for c in cands:
                live[(ticker, c[1])] = {"ask": c[2], "bid": c[3], "fair": c[9], "post": maker_price(c[3], c[2])}
            post = maker_price(bid, ask)
            e_post = edge_cents(fair, post, mcoef) if post else e

            usd, n = rec_stake(fair, ask, settings["bankroll"], settings["kelly"], settings["cap"], coef)
            # A real edge needs a real market: enough contracts at the ask and a sane bid/ask gap.
            liquid = depth >= max(MIN_DEPTH, n) and (bid is None or ask - bid <= 4)
            # Value is judged at the limit-order price (maker fee), but the bet must still be worth
            # taking at the ask in case the limit order doesn't fill.
            qualifies = e_post >= min_edge and e >= 0.5 and n_sig >= settings["min_signals"] and liquid
            all_cands.append({"sport": sport, "game": game, "start": start, "contract": text, "ticker": ticker,
                              "side": side, "ask": ask, "bid": bid, "post": post, "fair": fair, "edge": e,
                              "edge_post": e_post, "liquid": liquid,
                              "signals": ", ".join(sig)})
            pid = f"{today}-{ticker}-{side}"
            if qualifies and pid not in picked_today:
                picked_today.add(pid)
                g = grade(e, min_edge, n_sig)
                picks_to_add.append([pid, pt_str(now), sport, pt_str(start), game, text, ticker, side, post,
                                     round(fair, 4), round(e_post, 2), g, ", ".join(sig), "Engine", n, usd,
                                     "", "", "", "", "", "", "", ""])
                n_paper = max(n, 1)
                bets_to_add.append([pid, pt_str(now), sport, game, text, ticker, side, "Model pick", n_paper, post,
                                    round(n_paper * fee_cents(post, mcoef) / 100, 2), round(fair, 4), "", "Open", pid])
            if qualifies or any(p["ticker"] == ticker for p in existing_picks):
                history.append([pt_str(now), ticker, side, ask, bid, round(books_s, 4), probs["line"],
                                "" if rat_s is None else round(rat_s, 4), game, pt_str(start)])

    rows.sort(key=lambda x: -x[0])
    board = [r for e, r in rows if e >= -5][:400] or [r for _, r in rows[:100]]
    sheet.write_live_board(board)
    if picks_to_add:
        sheet.append("Picks", picks_to_add, "X")
    if bets_to_add:
        sheet.append("Bets", bets_to_add, "O")
    sheet.append_line_history(history)
    news_rows.sort(key=lambda r: r[0], reverse=True)
    sheet.write_news(news_rows[:200])

    # ---- account, orders, fills, settlement ---------------------------------
    status = {"last_refresh": pt_str(now), "scanned": scanned, "unmatched": unmatched,
              "credits": credits[-1] if credits else None}
    spent_today = exposure = 0.0
    if k.authenticated:
        try:
            bal = k.balance()
            status["balance"] = num(bal.get("balance")) / 100
            status["portfolio"] = num(bal.get("portfolio_value")) / 100
            exposure = sum(num(p.get("market_exposure_dollars")) for p in k.positions())
            start_of_day = int(datetime.now(PT).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
            spent_today = sum(num(f.get("count_fp")) * num(f.get("yes_price_dollars") if f.get("outcome_side") == "yes"
                                                          else f.get("no_price_dollars")) + num(f.get("fee_cost"))
                              for f in k.fills(min_ts=start_of_day))
            resting = k.orders(status="resting")
            rest_cost = sum(num(o.get("remaining_count_fp")) * (num(o.get("yes_price_dollars")) if o.get("outcome_side") == "yes"
                                                                else num(o.get("no_price_dollars"))) for o in resting)
            spent_today += rest_cost
            exposure += rest_cost
        except KalshiError as e:
            errors.append(f"kalshi account: {e}")
    status["spent_today"] = round(spent_today, 2)
    status["exposure"] = round(exposure, 2)

    picks = sheet.picks()
    budget = Budget(spent_today, exposure, settings["max_daily"], settings["max_exposure"], settings["max_order"])
    try:
        results = process(picks, settings, k if k.authenticated else None, live, now, budget)
    except Exception as e:  # noqa: BLE001
        errors.append(f"trader: {e}")
        results = []
    upd = []
    for r in results:
        upd.append((f"T{r.row}:W{r.row}", [[r.status, r.order_id or "", "" if r.filled is None else r.filled,
                                           "" if r.avg is None else r.avg]]))
    sheet.update_cells("Picks", upd)

    try:
        update_today(sheet, picks, live, settings, now)
    except Exception as e:  # noqa: BLE001
        errors.append(f"today tab: {e}")
    try:
        update_parlay(sheet, all_cands, settings, state, now)
    except Exception as e:  # noqa: BLE001
        errors.append(f"parlay tab: {e}")

    if k.authenticated:
        try:
            sync_fills(sheet, k, state, picks)
        except KalshiError as e:
            errors.append(f"fills: {e}")
    try:
        settle(sheet, data, state, now)
    except KalshiError as e:
        errors.append(f"settle: {e}")
    try:
        sheet.repair_charts()
    except Exception as e:  # noqa: BLE001
        errors.append(f"charts: {e}")

    prune_state(state, now)
    sheet.save_state(state)
    status["error"] = "; ".join(errors)[:300] if errors else "none"
    sheet.write_status(**status)
    log(f"done in {time.time() - t0:.0f}s: scanned {scanned}, unmatched {unmatched}, board {len(board)}, "
        f"new picks {len(picks_to_add)}, order updates {len(results)}, errors {len(errors)}")
    if errors:
        log("errors:", *errors)


def update_today(sheet: Sheet, picks: list[dict], live: dict, settings: dict, now: datetime):
    """Log ticked bets to the Bets tab, untick removals, then redraw the Today tab."""
    checked = sheet.read_today()
    bets = sheet.bets()
    ids = {b["id"]: b for b in bets}
    by_id = {p["id"]: p for p in picks}
    new = today_view.ledger_rows(checked, by_id, set(ids), settings, now)
    sheet.append("Bets", new, "O")
    gone = [ids[f"{pid}-me"]["row"] for pid, info in checked.items()
            if not info["checked"] and f"{pid}-me" in ids and ids[f"{pid}-me"]["result"] in ("Open", "")]
    if gone:
        sheet.delete_rows("Bets", gone)
    live_bid = {key: v for key, v in live.items() if v}
    rows, heads, boxes = today_view.build(picks, live_bid, settings, now, checked)
    sheet.write_today(rows, heads, boxes)


def update_parlay(sheet: Sheet, cands: list[dict], settings: dict, state: dict, now: datetime):
    day = now.astimezone(PT).strftime("%Y%m%d")
    key, lock_key = f"parlay:{day}", f"parlay_locked:{day}"
    checked = sheet.read_parlay_checked()
    locked = state.get(lock_key) == "1"
    if locked and state.get(key):
        p = json.loads(state[key])
        for c in p["legs"]:
            c["start"] = parse_iso(c["start"]) or c["start"]
    else:
        p = parlay_mod.plan(cands, settings, now)
        if p and (checked or now >= min(c["start"] for c in p["legs"]) - timedelta(minutes=30)):
            locked = True
            state[key], state[lock_key] = parlay_mod.to_json(p), "1"
            p = json.loads(state[key])
            for c in p["legs"]:
                c["start"] = parse_iso(c["start"]) or c["start"]
    if not p:
        checked = False
    bets = {b["id"]: b for b in sheet.bets()}
    coef = settings["fee_coef"]
    new = []
    if p and locked and f"PARLAY-{day}" not in bets:
        new.append(parlay_mod.ledger_row(p, f"PARLAY-{day}", "Model pick", now, coef))
    if p and checked and f"PARLAY-{day}-me" not in bets:
        new.append(parlay_mod.ledger_row(p, f"PARLAY-{day}-me", "Kalshi fill", now, coef))
    sheet.append("Bets", new, "O")
    mine = bets.get(f"PARLAY-{day}-me")
    if not checked and mine and mine["result"] in ("Open", ""):
        sheet.delete_rows("Bets", [mine["row"]])
    elig = parlay_mod.eligible_legs(cands, now)
    shown = {c["ticker"] for c in (p["legs"] if p else [])}
    rows, heads, box = parlay_mod.rows(p, now, locked, checked, [c for c in elig if c["ticker"] not in shown][:10])
    sheet.write_view("Parlay", rows, heads, [box] if box is not None else [], 10)


def sync_fills(sheet: Sheet, k: KalshiClient, state: dict, picks: list[dict]):
    since = int(float(state.get("fills_ts") or 0)) or int((datetime.now(timezone.utc) - timedelta(days=7)).timestamp())
    fills = k.fills(min_ts=since)
    have = {b["id"] for b in sheet.bets()}
    by_order = {p["order_id"]: p for p in picks if p.get("order_id")}
    by_ts = {(p["ticker"], p["side"]): p for p in picks}
    rows, newest = [], since
    for f in fills:
        fid = str(f.get("fill_id") or f.get("trade_id"))
        if not fid or fid in have:
            continue
        side = str(f.get("outcome_side", "")).upper()
        price = cents(f.get("yes_price_dollars") if side == "YES" else f.get("no_price_dollars"))
        p = by_order.get(f.get("order_id")) or by_ts.get((f.get("market_ticker") or f.get("ticker"), side))
        created = parse_iso(f.get("created_time") or "")
        if created:
            newest = max(newest, int(created.timestamp()))
        rows.append([fid, pt_str(created), p["sport"] if p else "", p["game"] if p else "",
                     p["contract"] if p else f.get("market_ticker") or f.get("ticker"),
                     f.get("market_ticker") or f.get("ticker"), side, "Kalshi fill", num(f.get("count_fp")), price,
                     num(f.get("fee_cost")), p["fair"] if p and p["fair"] else "", "", "Open", p["id"] if p else ""])
    sheet.append("Bets", rows, "O")
    state["fills_ts"] = str(newest)


def settle(sheet: Sheet, k: KalshiClient, state: dict, now: datetime):
    upd = []
    cache: dict = {}
    looked = 0
    for b in sheet.bets():
        if b["result"] not in ("Open", ""):
            continue
        t = b["ticker"]
        if "+" in str(t):
            legs, sides = str(t).split("+"), str(b["side"]).split("+")
            results = []
            for lt in legs:
                if lt not in cache and looked < 80:
                    looked += 1
                    try:
                        cache[lt] = k.market(lt)
                    except KalshiError:
                        cache[lt] = {}
                results.append(str((cache.get(lt) or {}).get("result") or "").lower())
            won = [(r == "yes") == (sd == "YES") if r in ("yes", "no") else None for r, sd in zip(results, sides)]
            if any(w is False for w in won):
                upd.append((f"N{b['row']}", [["Loss"]]))
            elif won and all(w is True for w in won):
                upd.append((f"N{b['row']}", [["Win"]]))
            continue
        start = parse_iso(state.get(f"start:{t}", ""))
        if b["close"] is None and start and now >= start:
            last = state.get(f"last:{t}:{b['side']}")
            if last:
                upd.append((f"M{b['row']}", [[float(last)]]))
        if b.get("pin_close") is None and start and now >= start:
            pin = state.get(f"pin:{t}:{b['side']}")
            if pin:
                upd.append((f"AA{b['row']}", [[float(pin)]]))
        if start and now < start + timedelta(hours=2):
            continue
        if t not in cache and looked < 80:
            looked += 1
            try:
                cache[t] = k.market(t)
            except KalshiError:
                cache[t] = {}
        mk = cache.get(t) or {}
        res = str(mk.get("result") or "").lower()
        if res in ("yes", "no"):
            win = (res == "yes") == (b["side"] == "YES")
            upd.append((f"N{b['row']}", [["Win" if win else "Loss"]]))
        elif mk.get("status") in ("finalized", "settled") and res not in ("yes", "no"):
            upd.append((f"N{b['row']}", [["Void"]]))
    sheet.update_cells("Bets", upd)


def prune_state(state: dict, now: datetime):
    for key in [k for k in state if k.startswith("open:KX")]:  # old per-contract keys (pre v6)
        state.pop(key, None)
    for key in list(state):
        if key.startswith(("open:ml:", "open:sp:", "open:tot:")):
            try:
                if now - parse_iso(json.loads(state[key])["s"]) > timedelta(days=3):
                    state.pop(key, None)
            except (ValueError, KeyError, TypeError):
                state.pop(key, None)
        elif key.startswith(("start:", "last:", "open:", "pin:")):
            t = key.split(":", 1)[1].rsplit(":", 1)[0] if key.startswith(("last:", "pin:")) else key.split(":", 1)[1]
            st = parse_iso(state.get(f"start:{t}", ""))
            if st and now - st > timedelta(days=3):
                state.pop(key, None)
        elif key.startswith("espn:"):
            try:
                if now - parse_iso(json.loads(state[key])["ts"]) > timedelta(hours=12):
                    state.pop(key, None)
            except (ValueError, KeyError, TypeError):
                state.pop(key, None)


def discover(sheet: Sheet):
    k = KalshiClient(env="PRODUCTION")
    found = {}
    for s in k.series_list(category="Sports"):
        t = s.get("ticker", "")
        if any(x in t for x in ("NFL", "NCAAF", "NBA", "NCAAMB", "NCAAB", "MLB", "CFB", "CBB")):
            found[f"series:{t}"] = f"{s.get('title')} | fee {s.get('fee_type')} x{s.get('fee_multiplier')}"
    state = sheet.load_state()
    state.update(found)
    sheet.save_state(state)
    log(f"found {len(found)} matching sports series; written to the State tab")
    for k_, v in sorted(found.items()):
        log(k_, v)


def check(sheet: Sheet):
    s = sheet.settings()
    log("sheet ok; mode", s["mode"], "env", s["env"], "sports", list(s["sports"]))
    k = kalshi_from_env(s["env"])
    log("kalshi key present:", k.authenticated)
    if k.authenticated:
        log("balance:", k.balance())
    log("odds key present:", bool(os.environ.get("ODDS_API_KEY")))


def main(argv=None):
    argv = argv or sys.argv[1:]
    cmd = argv[0] if argv else "refresh"
    sheet = Sheet(os.environ["SHEET_ID"], os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
    try:
        {"refresh": refresh, "discover": discover, "check": check}[cmd](sheet)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        try:
            sheet.write_status(last_refresh=pt_str(datetime.now(timezone.utc)), error=f"{type(e).__name__}: {e}"[:300])
        finally:
            sys.exit(1)


if __name__ == "__main__":
    main()
