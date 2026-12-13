"""Предматчевые рынки Фонбета для футбола и НБА, а также UEFA live."""
import gzip
import json
import time
import subprocess
from email.utils import parsedate_to_datetime
from functools import lru_cache

from sports_analysis.odds.bookmaker_odds import valid_point, valid_price
from sports_analysis.football.clubs import club_key
from sports_analysis.football.competitions import UEFA_CLUB_LEAGUES
from sports_analysis.football.match_context import download

BASE = "https://line-lb61-w.bk6bba-resources.com/ma/events"
PARAMS = "lang=ru&scopeMarket=1600"
URL = f"{BASE}/listBase?{PARAMS}"
HANDICAPS = (
    (927, 928), (910, 912), (989, 991), (1569, 1572), (1672, 1675),
    (1677, 1678), (1680, 1681), (1683, 1684), (1686, 1687),
    (1689, 1690), (1692, 1718),
)
TOTALS = (
    (930, 931), (1696, 1697), (1727, 1728), (1730, 1731), (1733, 1734),
    (1736, 1737), (1739, 1791), (1793, 1794), (1796, 1797), (1799, 1800),
    (1802, 1803), (986, 987),
)

HOME_TOTALS = (
    (1809, 1810), (1812, 1813), (1815, 1816), (1818, 1819),
    (1821, 1822), (1824, 1825), (1827, 1828), (1830, 1831),
)
AWAY_TOTALS = (
    (1854, 1871), (1873, 1874), (1880, 1881), (1883, 1884), (1886, 1887),
)


def event_id(feed, game, leagues, place, tolerance):
    teams = club_key(game.home), club_key(game.away)
    matches = [
        row["id"] for row in feed["events"]
        if row.get("sportId") in leagues and row.get("level") == 1 and row.get("place") == place
        and not row.get("specialTableId") and not row.get("noEventView")
        and isinstance(row.get("startTime"), int)
        and abs(row["startTime"] - game.start.timestamp()) <= tolerance
        and all(team in {club_key(row[field]) for field in (side, side + "Aliases") if row.get(field)}
                for team, side in zip(teams, ("team1", "team2")))
    ]
    if len(matches) == 1 and not blocked(feed, matches[0]):
        return matches[0]
    return None


def blocked(feed, ident):
    return any(row.get("eventId") == ident for row in feed.get("eventBlocks", []))


def prices_from_feed(feed, game):
    leagues = {row["id"] for row in feed["sports"] if row.get("tournamentInfoId") == 144}
    ident = event_id(feed, game, leagues, "line", 0)
    return market_prices(feed, ident) if ident is not None else {}


def market_prices(feed, ident, *, live=False, expanded=False, two_way=False):
    offers = [row["factors"] for row in feed["customFactors"] if row.get("e") == ident]
    if len(offers) != 1:
        return {}

    factors, duplicates = {}, set()
    for item in offers[0]:
        code = item.get("f")
        if code in factors:
            duplicates.add(code)
        factors[code] = item
    for code in duplicates:
        del factors[code]

    prices = {}
    if live or expanded:
        sides = {"H": 921, "A": 923} if two_way else {"H": 921, "D": 922, "A": 923}
        outcomes = {side: factors.get(code, {}).get("v") for side, code in sides.items()}
        if all(valid_price(price) for price in outcomes.values()) and (not two_way or 922 not in factors):
            prices.update(outcomes)
    markets = (
        (HANDICAPS, "handicap_home", "handicap_away", -1),
        (TOTALS, "total_over", "total_under", 1),
    )
    if expanded and not two_way and not live:
        markets += (
            (HOME_TOTALS, "home_over", "home_under", 1),
            (AWAY_TOTALS, "away_over", "away_under", 1),
        )
    for pairs, first, second, sign in markets:
        for left, right in pairs if expanded else pairs[:1]:
            a, b = factors.get(left, {}), factors.get(right, {})
            point, other_point = a.get("p"), b.get("p")
            if (not isinstance(point, int) or not isinstance(other_point, int)
                    or other_point != sign * point or (sign == 1 and point <= 0)
                    or not valid_price(a.get("v")) or not valid_price(b.get("v"))
                    or not valid_point(point / 100)):
                continue
            prices.setdefault(f"{first}_{point / 100 or 0:g}", a["v"])
            prices.setdefault(f"{second}_{other_point / 100 or 0:g}", b["v"])
    return prices


def read_feed(url):
    raw = download(url)
    return json.loads(gzip.decompress(raw) if raw.startswith(b"\x1f\x8b") else raw)


@lru_cache(maxsize=2)
def league_feed(bucket):
    return read_feed(URL)


@lru_cache(maxsize=128)
def event_feed(ident, bucket):
    return read_feed(f"{BASE}/event?eventId={ident}&{PARAMS}")


def prematch_prices(game, *, two_way=False):
    if not game.available():
        return {}
    bucket = int(time.monotonic() // 90)
    feed = league_feed(bucket)
    leagues = {row["id"] for row in feed["sports"]
               if row.get("parentId") == (3 if two_way else 1)
               and (not two_way or row.get("name", "").startswith(("НБА.", "НБА ")))}
    if game.league in UEFA_CLUB_LEAGUES:
        ident = uefa_event_id(feed, game, "line")
    else:
        ident = event_id(feed, game, leagues, "line", 600)
    if ident is None:
        return {}
    prices = market_prices(feed, ident, expanded=True, two_way=two_way)
    try:
        detail = event_feed(ident, bucket)
        if blocked(detail, ident):
            return {}
        root = next((row for row in detail["events"] if row["id"] == ident), None)
        if root and root.get("level") == 1 and root.get("place") == "line":
            prices = market_prices(detail, ident, expanded=True, two_way=two_way)
    except (OSError, EOFError, ValueError, KeyError, TypeError):
        pass
    return prices if game.available() else {}


def football_prices(game):
    return prematch_prices(game)


def live_snapshot():
    response = subprocess.run(
        ["/usr/bin/curl", "--disable", "--fail", "--silent", "--max-time", "12",
         "--compressed", "--write-out", "\n%header{date}\n%header{age}", URL],
        capture_output=True, check=True,
    )
    body, date_header, age = response.stdout.rsplit(b"\n", 2)
    if int(age or b"0") != 0:
        raise ValueError("Фонбет вернул кэшированный снимок.")
    stamp = parsedate_to_datetime(date_header.decode("ascii"))
    if stamp.tzinfo is None:
        raise ValueError("Фонбет не указал часовой пояс снимка.")
    return json.loads(body), stamp


def uefa_event_id(feed, game, place):
    tournament = {"ucl": 93, "uel": 43, "uecl": 92}.get(game.league)
    if tournament is None:
        return None
    leagues = {row["id"] for row in feed["sports"]
               if row.get("tournamentInfoId") == tournament and row.get("parentId") == 1}
    return event_id(feed, game, leagues, place, 600)


def live_quotes(snapshot, game, score, now, max_age):
    feed, stamp = snapshot
    if stamp <= game.start or not 0 <= (now - stamp).total_seconds() <= max_age:
        return []
    ident = uefa_event_id(feed, game, "live")
    if ident is None:
        return []
    misc = [row for row in feed.get("eventMiscs", []) if row.get("id") == ident]
    if len(misc) != 1 or misc[0].get("fin") or misc[0].get("st1") == "notStarted":
        return []
    if (misc[0].get("score1"), misc[0].get("score2")) != score:
        return []
    return [(market, price, "Фонбет", stamp)
            for market, price in market_prices(feed, ident, live=True).items()]
