"""Google Sheets I/O for the Danger Zone Betting Model sheet (gspread + service account).

The engine only writes engine-owned cells: Live Board A:P, Picks A:P and T:X, Bets A:O,
Line History, News, State and Settings B41:B49. Formula columns are never touched.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
from google.oauth2.service_account import Credentials

PT = ZoneInfo("America/Los_Angeles")
EPOCH = datetime(1899, 12, 30)
SPORTS_ROWS = (24, 28)
SIGNAL_ROWS = (32, 37)


def pt_str(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone(PT).strftime("%Y-%m-%d %H:%M:%S")


def from_serial(v) -> datetime | None:
    """Sheet serial date (PT wall time) -> aware datetime."""
    if v in (None, ""):
        return None
    try:
        return (EPOCH + timedelta(days=float(v))).replace(tzinfo=PT)
    except (TypeError, ValueError):
        try:
            return datetime.fromisoformat(str(v)).replace(tzinfo=PT)
        except ValueError:
            return None


def _f(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


class Sheet:
    def __init__(self, sheet_id: str, service_account_json: str):
        info = json.loads(service_account_json)
        creds = Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        self.gc = gspread.authorize(creds)
        self.book = self.gc.open_by_key(sheet_id)
        self._ws = {}

    def ws(self, title: str):
        if title not in self._ws:
            self._ws[title] = self.book.worksheet(title)
        return self._ws[title]

    def get(self, title: str, rng: str) -> list[list]:
        return self.ws(title).get(rng, value_render_option="UNFORMATTED_VALUE") or []

    def put(self, title: str, rng: str, values: list[list]):
        self.ws(title).update(range_name=rng, values=values, value_input_option="USER_ENTERED")

    # ---- settings ---------------------------------------------------
    def settings(self) -> dict:
        v = self.get("Settings", "A1:F40")
        cell = lambda r, c=1: (v[r - 1][c] if len(v) >= r and len(v[r - 1]) > c else None)
        s = {
            "bankroll": _f(cell(5), 0), "kelly": _f(cell(6), 0.25), "cap": _f(cell(7), 0.02),
            "parlay": _f(cell(8), 0.5), "fee_coef": _f(cell(9), 0.07), "w_market": _f(cell(10), 0.7),
            "max_adj": _f(cell(11), 6), "min_signals": int(_f(cell(12), 2)),
            "max_order": _f(cell(13), 25), "max_daily": _f(cell(14), 100), "max_exposure": _f(cell(15), 300),
            "mode": str(cell(16) or "OFF").upper(), "kill": bool(cell(17)) and str(cell(17)).upper() != "FALSE",
            "env": str(cell(18) or "DEMO").upper(), "stage": cell(19), "version": cell(20),
            "maker_fee_coef": _f(cell(21), 0.0175),
            "sports": {}, "signals": {},
        }
        for r in range(SPORTS_ROWS[0], SPORTS_ROWS[1] + 1):
            row = v[r - 1] if len(v) >= r else []
            if row and row[0]:
                s["sports"][row[0]] = {
                    "min_edge": _f(row[1] if len(row) > 1 else None, 99),
                    "series": [t.strip() for t in str(row[2] if len(row) > 2 else "").split(",") if t.strip()],
                    "odds_key": str(row[3]) if len(row) > 3 else "",
                    "margin_sd": _f(row[4] if len(row) > 4 else None, 13),
                    "total_sd": _f(row[5] if len(row) > 5 else None, 13),
                }
        for r in range(SIGNAL_ROWS[0], SIGNAL_ROWS[1] + 1):
            row = v[r - 1] if len(v) >= r else []
            if row and row[0]:
                s["signals"][row[0]] = _f(row[1] if len(row) > 1 else None, 0)
        return s

    def write_status(self, **kv):
        order = ["last_refresh", "balance", "portfolio", "credits", "scanned", "unmatched", "error",
                 "spent_today", "exposure"]
        cur = self.get("Settings", "B41:B49")
        vals = [[(cur[i][0] if i < len(cur) and cur[i] else "")] for i in range(9)]
        for i, k in enumerate(order):
            if k in kv and kv[k] is not None:
                vals[i] = [kv[k]]
        self.put("Settings", "B41:B49", vals)

    # ---- state (key/value) -------------------------------------------
    def load_state(self) -> dict:
        rows = self.get("State", "A2:C")
        return {r[0]: (r[1] if len(r) > 1 else "") for r in rows if r and r[0]}

    def save_state(self, state: dict, keep_days: int = 4):
        now = datetime.now(PT)
        rows = []
        ladder = ("last:", "start:", "open:", "pin:")
        ordered = sorted(state.items(), key=lambda kv: kv[0].startswith(ladder))  # bookkeeping keys first
        for k, v in ordered:
            if isinstance(v, (dict, list)):
                v = json.dumps(v, separators=(",", ":"))
            rows.append([k, "'" + str(v), pt_str(now)])  # leading ' keeps it text (no date/number parsing)
        rows = rows[:1990]
        ws = self.ws("State")
        ws.batch_clear(["A2:C"])
        if rows:
            self.put("State", f"A2:C{len(rows) + 1}", rows)

    # ---- tables -------------------------------------------------------
    def write_live_board(self, rows: list[list]):
        ws = self.ws("Live Board")
        ws.batch_clear(["A2:P1000"])
        if rows:
            self.put("Live Board", f"A2:P{len(rows) + 1}", rows[:999])

    def picks(self) -> list[dict]:
        rows = self.get("Picks", "A2:Y")
        out = []
        for i, r in enumerate(rows, start=2):
            r = list(r) + [""] * (25 - len(r))
            if not r[0]:
                continue
            out.append({
                "row": i, "id": r[0], "logged": from_serial(r[1]), "sport": r[2], "start": from_serial(r[3]),
                "game": r[4], "contract": r[5], "ticker": r[6], "side": str(r[7]).upper(),
                "price": _f(r[8]), "fair": _f(r[9]), "edge": _f(r[10]), "rec_n": int(_f(r[14], 0)),
                "action": str(r[16]).strip(), "max_price": _f(r[17]), "want_n": _f(r[18]),
                "status": str(r[19]), "order_id": str(r[20]), "filled": _f(r[21], 0), "avg": _f(r[22]),
                "default_max": _f(r[24]), "grade": r[11], "signals": r[12], "notes": r[23],
            })
        return out

    def append(self, title: str, rows: list[list], last_col: str):
        if not rows:
            return
        col_a = self.ws(title).col_values(1)
        start = len(col_a) + 1
        self.put(title, f"A{start}:{last_col}{start + len(rows) - 1}", rows)

    def update_cells(self, title: str, updates: list[tuple[str, list[list]]]):
        if updates:
            self.ws(title).batch_update([{"range": r, "values": v} for r, v in updates],
                                        value_input_option="USER_ENTERED")

    def bets(self) -> list[dict]:
        rows = self.get("Bets", "A2:AA")
        out = []
        for i, r in enumerate(rows, start=2):
            r = list(r) + [""] * (27 - len(r))
            if not r[0]:
                continue
            out.append({"row": i, "id": str(r[0]), "date": from_serial(r[1]), "sport": r[2], "ticker": r[5],
                        "side": str(r[6]).upper(), "source": r[7], "n": _f(r[8], 0), "price": _f(r[9]),
                        "close": _f(r[12]), "result": str(r[13]), "pick_id": r[14], "pin_close": _f(r[26])})
        return out

    def overrides(self) -> dict:
        rows = self.get("Overrides", "A2:F")
        now = datetime.now(PT)
        out = {}
        for r in rows:
            r = list(r) + [""] * (6 - len(r))
            if not r[0]:
                continue
            exp = from_serial(r[5])
            if exp and exp < now:
                continue
            out[(str(r[0]).strip(), str(r[1]).upper() or "YES")] = _f(r[2], 0)
        return out

    # ---- Today tab -----------------------------------------------------
    def read_today(self) -> dict:
        """Pick ID -> {'checked', 'price', 'contracts'} for rows on the Today tab."""
        try:
            rows = self.get("Today", "A1:N400")
        except gspread.exceptions.WorksheetNotFound:
            return {}
        out = {}
        for r in rows:
            r = list(r) + [""] * (14 - len(r))
            pid = str(r[13]).strip()
            if not pid or pid == "Pick ID":
                continue
            out[pid] = {"checked": r[0] is True or str(r[0]).upper() == "TRUE",
                        "price": _f(r[6]) or _f(r[5]), "contracts": int(_f(r[12], 0)) or None}
        return out

    def read_parlay_checked(self) -> bool:
        try:
            rows = self.get("Parlay", "A1:B12")
        except gspread.exceptions.WorksheetNotFound:
            return False
        for i, r in enumerate(rows):
            if r and r[0] == "I bet this" and i + 1 < len(rows) and rows[i + 1]:
                v = rows[i + 1][0]
                return v is True or str(v).upper() == "TRUE"
        return False

    def write_today(self, rows: list[list], heads: list[int], boxes: list[int]):
        self.write_view("Today", rows, heads, boxes, 14)

    def write_view(self, title: str, rows: list[list], heads: list[int], boxes: list[int], width: int):
        ws = self.ws(title)
        sid = ws.id
        last = chr(ord("A") + width - 1)
        ws.batch_clear([f"A1:{last}400"])
        ws.update(range_name=f"A1:{last}{len(rows)}", values=rows, value_input_option="USER_ENTERED")
        rng = lambda r0, r1, c0, c1: {"sheetId": sid, "startRowIndex": r0, "endRowIndex": r1,
                                      "startColumnIndex": c0, "endColumnIndex": c1}
        reqs = [
            {"setDataValidation": {"range": rng(0, 400, 0, 1)}},  # clear old checkboxes
            {"repeatCell": {"range": rng(1, 400, 0, width - 1), "cell": {"userEnteredFormat": {}},
                            "fields": "userEnteredFormat.backgroundColor,userEnteredFormat.textFormat"}},
        ]
        navy = {"red": 0.12, "green": 0.16, "blue": 0.27}
        for i in [h for h in heads if h > 0]:
            is_cols = len([x for x in rows[i] if x != ""]) > 2
            reqs.append({"repeatCell": {"range": rng(i, i + 1, 0, width), "cell": {"userEnteredFormat": (
                {"backgroundColor": navy, "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}}}
                if is_cols else
                {"backgroundColor": {"red": 0.9, "green": 0.93, "blue": 0.98}, "textFormat": {"bold": True, "fontSize": 12, "foregroundColor": navy}})},
                "fields": "userEnteredFormat.backgroundColor,userEnteredFormat.textFormat"}})
        for i in boxes:
            reqs.append({"setDataValidation": {"range": rng(i, i + 1, 0, 1), "rule": {"condition": {"type": "BOOLEAN"}}}})
        self.book.batch_update({"requests": reqs})

    def delete_rows(self, title: str, row_numbers: list[int]):
        ws = self.ws(title)
        for r in sorted(set(row_numbers), reverse=True):
            ws.delete_rows(r)

    def append_line_history(self, rows: list[list], max_rows: int = 4500):
        if not rows:
            return
        ws = self.ws("Line History")
        n = len(ws.col_values(1))
        if n + len(rows) > max_rows:
            drop = n + len(rows) - max_rows + 500
            ws.delete_rows(2, min(n, 1 + drop))
        self.append("Line History", rows, "J")

    def write_news(self, rows: list[list]):
        ws = self.ws("News")
        ws.batch_clear(["A2:H1000"])
        if rows:
            self.put("News", f"A2:H{len(rows) + 1}", rows[:300])

    # ---- charts ---------------------------------------------------------
    def repair_charts(self):
        """Sheets drops chart series that had no numbers when the chart was made.
        Once Performance has data, put the series back."""
        meta = self.book.fetch_sheet_metadata({"fields": "sheets(properties(title),charts(chartId,spec(title,basicChart(series))))"})
        perf = self.get("Performance", "C26:F26")
        if not perf or not perf[0] or perf[0][0] in ("", None):
            return
        want = {
            "Profit vs what the model expected ($)": ("LINE", (24, 400), 0, [2, 3]),
            "Calibration: predicted vs actual win rate": ("COLUMN", (14, 20), 0, [4, 5]),
        }
        reqs = []
        for sh in meta.get("sheets", []):
            for ch in sh.get("charts", []) or []:
                spec = ch.get("spec", {})
                if spec.get("title") in want and not spec.get("basicChart", {}).get("series"):
                    ctype, (r0, r1), dom, cols = want[spec["title"]]
                    src = lambda c: {"sourceRange": {"sources": [{"sheetId": 4, "startRowIndex": r0, "endRowIndex": r1,
                                                                   "startColumnIndex": c, "endColumnIndex": c + 1}]}}
                    reqs.append({"updateChartSpec": {"chartId": ch["chartId"], "spec": {
                        "title": spec["title"], "basicChart": {
                            "chartType": ctype, "legendPosition": "BOTTOM_LEGEND", "headerCount": 1,
                            "domains": [{"domain": src(dom)}],
                            "series": [{"series": src(c), "targetAxis": "LEFT_AXIS"} for c in cols]}}}})
        if reqs:
            self.book.batch_update({"requests": reqs})
