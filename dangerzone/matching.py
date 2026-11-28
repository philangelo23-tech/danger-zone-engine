"""Link Kalshi markets to sportsbook events and work out what each contract pays on.

Pro leagues use team-code maps (Kalshi tickers carry codes such as KXNFLGAME-26NOV26CHIDET-CHI).
College games fall back to matching the words in the market text against team names.
Anything that can't be matched confidently is skipped and counted, never guessed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

NFL = {
    "Arizona Cardinals": ["ARI"], "Atlanta Falcons": ["ATL"], "Baltimore Ravens": ["BAL"],
    "Buffalo Bills": ["BUF"], "Carolina Panthers": ["CAR"], "Chicago Bears": ["CHI"],
    "Cincinnati Bengals": ["CIN"], "Cleveland Browns": ["CLE"], "Dallas Cowboys": ["DAL"],
    "Denver Broncos": ["DEN"], "Detroit Lions": ["DET"], "Green Bay Packers": ["GB", "GNB"],
    "Houston Texans": ["HOU"], "Indianapolis Colts": ["IND"], "Jacksonville Jaguars": ["JAX", "JAC"],
    "Kansas City Chiefs": ["KC", "KAN"], "Las Vegas Raiders": ["LV", "LVR"], "Los Angeles Chargers": ["LAC"],
    "Los Angeles Rams": ["LAR", "LA"], "Miami Dolphins": ["MIA"], "Minnesota Vikings": ["MIN"],
    "New England Patriots": ["NE", "NWE"], "New Orleans Saints": ["NO", "NOR"], "New York Giants": ["NYG"],
    "New York Jets": ["NYJ"], "Philadelphia Eagles": ["PHI"], "Pittsburgh Steelers": ["PIT"],
    "San Francisco 49ers": ["SF", "SFO"], "Seattle Seahawks": ["SEA"], "Tampa Bay Buccaneers": ["TB", "TAM"],
    "Tennessee Titans": ["TEN"], "Washington Commanders": ["WAS", "WSH"],
}
NBA = {
    "Atlanta Hawks": ["ATL"], "Boston Celtics": ["BOS"], "Brooklyn Nets": ["BKN", "BRK"],
    "Charlotte Hornets": ["CHA", "CHO"], "Chicago Bulls": ["CHI"], "Cleveland Cavaliers": ["CLE"],
    "Dallas Mavericks": ["DAL"], "Denver Nuggets": ["DEN"], "Detroit Pistons": ["DET"],
    "Golden State Warriors": ["GSW", "GS"], "Houston Rockets": ["HOU"], "Indiana Pacers": ["IND"],
    "Los Angeles Clippers": ["LAC"], "Los Angeles Lakers": ["LAL"], "Memphis Grizzlies": ["MEM"],
    "Miami Heat": ["MIA"], "Milwaukee Bucks": ["MIL"], "Minnesota Timberwolves": ["MIN"],
    "New Orleans Pelicans": ["NOP", "NO"], "New York Knicks": ["NYK", "NY"], "Oklahoma City Thunder": ["OKC"],
    "Orlando Magic": ["ORL"], "Philadelphia 76ers": ["PHI"], "Phoenix Suns": ["PHX", "PHO"],
    "Portland Trail Blazers": ["POR"], "Sacramento Kings": ["SAC"], "San Antonio Spurs": ["SAS", "SA"],
    "Toronto Raptors": ["TOR"], "Utah Jazz": ["UTA", "UTAH"], "Washington Wizards": ["WAS", "WSH"],
}
MLB = {
    "Arizona Diamondbacks": ["ARI", "AZ"], "Athletics": ["ATH", "OAK"], "Oakland Athletics": ["OAK", "ATH"],
    "Atlanta Braves": ["ATL"], "Baltimore Orioles": ["BAL"], "Boston Red Sox": ["BOS"],
    "Chicago Cubs": ["CHC"], "Chicago White Sox": ["CWS", "CHW"], "Cincinnati Reds": ["CIN"],
    "Cleveland Guardians": ["CLE"], "Colorado Rockies": ["COL"], "Detroit Tigers": ["DET"],
    "Houston Astros": ["HOU"], "Kansas City Royals": ["KC", "KCR"], "Los Angeles Angels": ["LAA"],
    "Los Angeles Dodgers": ["LAD"], "Miami Marlins": ["MIA"], "Milwaukee Brewers": ["MIL"],
    "Minnesota Twins": ["MIN"], "New York Mets": ["NYM"], "New York Yankees": ["NYY"],
    "Philadelphia Phillies": ["PHI"], "Pittsburgh Pirates": ["PIT"], "San Diego Padres": ["SD", "SDP"],
    "San Francisco Giants": ["SF", "SFG"], "Seattle Mariners": ["SEA"], "St. Louis Cardinals": ["STL"],
    "Tampa Bay Rays": ["TB", "TBR"], "Texas Rangers": ["TEX"], "Toronto Blue Jays": ["TOR"],
    "Washington Nationals": ["WSH", "WAS", "WSN"],
}
CODES = {"NFL": NFL, "NBA": NBA, "MLB": MLB}

MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}
STOP = {"at", "vs", "the", "of", "and", "university", "u", "game", "winner", "will", "win", "wins", "by",
        "over", "under", "points", "point", "runs", "run", "goals", "total", "more", "than"}
# Words shared by many college names; on their own they prove nothing ("South Alabama" vs "South Dakota St").
GENERIC = {"state", "south", "north", "east", "west", "central", "northern", "southern", "eastern", "western",
           "college", "univ", "a", "m", "am", "international", "upstate", "city", "valley", "coast"}


def tokens(text: str) -> set[str]:
    t = (text or "").lower().replace("&", " ").replace("'", "")
    t = re.sub(r"\bst\.?$", "state", t.strip())
    t = re.sub(r"\bst\.\s", "state ", t)
    return {w for w in re.findall(r"[a-z0-9]+", t) if w not in STOP and not w.replace(".", "").isdigit()}


def event_date(event_ticker: str) -> datetime | None:
    """KXNFLGAME-26NOV26CHIDET -> 2026-11-26."""
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", event_ticker or "")
    if not m or m.group(2) not in MONTHS:
        return None
    try:
        return datetime(2000 + int(m.group(1)), MONTHS[m.group(2)], int(m.group(3)), tzinfo=timezone.utc)
    except ValueError:
        return None


def market_kind(series_ticker: str) -> str:
    s = (series_ticker or "").upper()
    if "SPREAD" in s:
        return "Spread"
    if "TOTAL" in s:
        return "Total"
    return "Moneyline"


def threshold(market: dict) -> float | None:
    k = market.get("floor_strike")
    if k is None:
        return None
    k = float(k)
    # "greater_or_equal" on a whole number k means at least k, i.e. more than k - 0.5.
    if market.get("strike_type") == "greater_or_equal" and k == int(k):
        return k - 0.5
    return k


def _code_suffix(market_ticker: str) -> str:
    tail = (market_ticker or "").rsplit("-", 1)[-1]
    return re.sub(r"\d+(\.\d+)?$", "", tail).upper()


def _event_codes(event_ticker: str) -> str:
    m = re.search(r"-\d{2}[A-Z]{3}\d{2}([A-Z]+)", event_ticker or "")
    return m.group(1) if m else ""


@dataclass
class Match:
    event: dict            # summarized odds event
    team: str | None       # team the YES side backs (None for totals)
    kind: str
    strike: float | None


def _team_by_code(sport: str, code: str, ev: dict) -> str | None:
    table = CODES.get(sport)
    if not table or not code:
        return None
    for team in (ev["home"], ev["away"]):
        if code in table.get(team, []):
            return team
    return None


def _score(text_tokens: set[str], team: str) -> int:
    return len((text_tokens & tokens(team)) - GENERIC)


def same_game_day(day: datetime | None, start: datetime) -> bool:
    """Kalshi's ticker date is the game's local (US Eastern) date."""
    if day is None:
        return True
    local = start.astimezone(ET).date()
    return local == day.date() or (local == (day + timedelta(days=1)).date() and start.astimezone(ET).hour < 6)


def find_event(sport: str, market: dict, odds_events: list[dict]) -> dict | None:
    """Pick the sportsbook event for this Kalshi market, or None if unsure."""
    day = event_date(market.get("event_ticker", ""))
    codes = _event_codes(market.get("event_ticker", ""))
    text = tokens(" ".join(str(market.get(k, "")) for k in ("title", "subtitle", "yes_sub_title", "no_sub_title")))
    best, best_score = None, 0
    for ev in odds_events:
        try:
            start = datetime.fromisoformat(ev["start"].replace("Z", "+00:00"))
        except (KeyError, ValueError, AttributeError):
            continue
        if not same_game_day(day, start):
            continue
        table = CODES.get(sport)
        if table and codes:
            hc, ac = table.get(ev["home"], []), table.get(ev["away"], [])
            if any(codes == a + h or codes == h + a for a in ac for h in hc):
                return ev
        s = min(_score(text, ev["home"]), _score(text, ev["away"]))
        if s > best_score:
            best, best_score = ev, s
    return best if best_score >= 1 else None


def match_market(sport: str, series_ticker: str, market: dict, odds_events: list[dict]) -> Match | None:
    ev = find_event(sport, market, odds_events)
    if not ev:
        return None
    kind = market_kind(series_ticker)
    strike = threshold(market)
    if kind == "Total":
        return Match(ev, None, kind, strike) if strike is not None else None
    team = _team_by_code(sport, _code_suffix(market.get("ticker", "")), ev)
    if not team:
        yes_text = tokens(str(market.get("yes_sub_title", "")))
        hs, as_ = _score(yes_text, ev["home"]), _score(yes_text, ev["away"])
        if hs == as_:
            return None
        team = ev["home"] if hs > as_ else ev["away"]
    if kind == "Spread" and strike is None:
        return None
    return Match(ev, team, kind, strike)
