"""End-to-end smoke test of one engine cycle with fake Kalshi, odds, ESPN and sheet."""
from datetime import datetime, timedelta, timezone

from dangerzone import run

START = (datetime.now(timezone.utc) + timedelta(hours=5)).replace(microsecond=0)
DAY = START.strftime("%y") + START.strftime("%b").upper() + START.strftime("%d")


class FakeSheet:
    def __init__(self):
        self.board, self.appended, self.cells, self.state, self.status = [], {}, {}, {}, {}
        self.picks_rows = []

    def settings(self):
        return {"bankroll": 1000, "kelly": 0.25, "cap": 0.02, "parlay": 0.5, "fee_coef": 0.07, "w_market": 0.7,
                "max_adj": 6, "min_signals": 2, "max_order": 25, "max_daily": 100, "max_exposure": 300,
                "mode": "DRY RUN", "kill": False, "env": "DEMO", "stage": "Paper", "version": 1,
                "sports": {"NFL": {"min_edge": 3, "series": ["KXNFLGAME"], "odds_key": "americanfootball_nfl",
                                   "margin_sd": 13.5, "total_sd": 13.5}},
                "signals": {"sharp_move": 1, "power_rating": 1, "pinnacle_edge": 1, "consensus_tight": 0.5,
                            "injury_news": 0.5, "analyst": 1}}

    def load_state(self):
        return dict(self.state)

    def save_state(self, s):
        self.state = s

    def overrides(self):
        return {}

    def picks(self):
        return self.picks_rows

    def write_live_board(self, rows):
        self.board = rows

    def append(self, title, rows, col):
        self.appended.setdefault(title, []).extend(rows)
        if title == "Picks":
            for r in rows:
                self.picks_rows.append({"row": 2, "id": r[0], "sport": r[2], "start": START, "game": r[4],
                                        "contract": r[5], "ticker": r[6], "side": r[7], "price": r[8], "fair": r[9],
                                        "edge": r[10], "rec_n": r[14], "action": "Approve", "max_price": None,
                                        "want_n": None, "status": "", "order_id": "", "filled": 0, "avg": None,
                                        "default_max": 60})

    def append_line_history(self, rows):
        self.appended.setdefault("Line History", []).extend(rows)

    def write_news(self, rows):
        self.news = rows

    def update_cells(self, title, upd):
        self.cells.setdefault(title, []).extend(upd)

    def bets(self):
        return []

    def repair_charts(self):
        pass

    def read_today(self):
        return {}

    def write_today(self, rows, heads, boxes):
        self.today = (rows, heads, boxes)

    def delete_rows(self, title, rows):
        pass

    def read_parlay_checked(self):
        return False

    def write_view(self, title, rows, heads, boxes, width):
        self.views = getattr(self, "views", {})
        self.views[title] = rows

    def write_status(self, **kv):
        self.status.update(kv)


class FakeKalshi:
    authenticated = False

    def open_markets(self, series):
        return [{"ticker": f"KXNFLGAME-{DAY}KCBUF-KC", "event_ticker": f"KXNFLGAME-{DAY}KCBUF",
                 "yes_sub_title": "Kansas City", "yes_ask_dollars": "0.3800", "yes_bid_dollars": "0.3700",
                 "no_ask_dollars": "0.6300", "no_bid_dollars": "0.6200", "yes_ask_size_fp": "500.00",
                 "yes_bid_size_fp": "300.00", "close_time": START.isoformat()}]


def test_one_cycle(monkeypatch):
    sh = FakeSheet()
    monkeypatch.setattr(run, "kalshi_from_env", lambda env: FakeKalshi())
    monkeypatch.setattr(run, "KalshiClient", lambda env="PRODUCTION": FakeKalshi())
    ev = [{"id": "e1", "home": "Buffalo Bills", "away": "Kansas City Chiefs", "start": START.isoformat(),
           "ml": {"Buffalo Bills": 0.56, "Kansas City Chiefs": 0.44}, "ml_n": 6,
           "ml_spread": {"Buffalo Bills": 0.01, "Kansas City Chiefs": 0.01},
           "pin": {"Kansas City Chiefs": 0.45}, "spread": {}, "total": None}]
    monkeypatch.setattr(run, "get_odds", lambda *a, **k: ev)
    monkeypatch.setattr(run.dist, "load_nfl_table", lambda state, now: None)
    monkeypatch.setattr(run.espn, "scoreboard", lambda sport, d: [])
    monkeypatch.setattr(run.espn, "news", lambda sport, n: [])
    run.refresh(sh)
    assert sh.board and sh.board[0][7] == "YES" and sh.board[0][8] == 38 and sh.appended["Picks"][0][8] == 37
    assert sh.appended.get("Picks"), "KC at 38c vs 44% books should qualify (pinnacle_edge + consensus_tight)"
    assert sh.appended["Bets"][0][7] == "Model pick"
    status = sh.cells["Picks"][0][1][0][0]
    assert status.startswith("Dry run"), status
    assert sh.status["error"] == "none", sh.status["error"]
    assert "Parlay" in sh.views
    rows, heads, boxes = sh.today
    assert boxes and rows[boxes[0]][3] == "Kansas City Chiefs to win" and rows[boxes[0]][4] == "Winner"
