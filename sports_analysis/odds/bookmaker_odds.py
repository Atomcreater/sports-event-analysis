"""Предматчевые коэффициенты из The Odds API."""

import json
import math
import os
import re
import ssl
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from threading import Lock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from sports_analysis.football.competitions import COMPETITIONS
from sports_analysis.football.clubs import NAMES, club_key
from sports_analysis.football.competitions import name_key, team_name


API = "https://api.the-odds-api.com/v4/sports"
LONDON = ZoneInfo("Europe/London")
TEAM_NAMES = {
    "brightonandhovealbion": "brighton",
    "coventrycity": "coventry",
    "hullcity": "hull",
    "ipswichtown": "ipswich",
    "leedsunited": "leeds",
    "leicestercity": "leicester",
    "lutontown": "luton",
    "manchestercity": "mancity",
    "manchesterunited": "manunited",
    "newcastleunited": "newcastle",
    "norwichcity": "norwich",
    "nottinghamforest": "nottmforest",
    "tottenhamhotspur": "tottenham",
    "westbromwichalbion": "westbrom",
    "westhamunited": "westham",
    "wolverhamptonwanderers": "wolves",
}


def team_key(name):
    key = re.sub(r"[^a-z0-9]", "", name.lower())
    return TEAM_NAMES.get(key, key)


def request_json(url, params):
    address = f"{url}?{urlencode(params)}"
    try:
        with urlopen(address, timeout=20) as response:
            return json.load(response)
    except HTTPError as error:
        try:
            body = error.read(8192)
        except OSError:
            body = b""
        raise http_failure(error.code, body) from None
    except URLError as error:
        if not isinstance(error.reason, ssl.SSLCertVerificationError):
            raise ValueError("Не удалось установить соединение с The Odds API.") from None
    except (TimeoutError, json.JSONDecodeError):
        raise ValueError("The Odds API не вернул корректный ответ.") from None

    # Передаём URL с ключом через stdin, чтобы его не было в аргументах процесса.
    response = subprocess.run(
        ["/usr/bin/curl", "--disable", "--silent", "--max-time", "20",
         "--write-out", "\n%{http_code}", "--config", "-"],
        input=f'url = "{address}"\n', text=True, capture_output=True, check=False,
    )
    if response.returncode:
        raise ValueError("Системный curl не смог подключиться к The Odds API.")
    body, _, status = response.stdout.rpartition("\n")
    if status != "200":
        raise http_failure(status, body)
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        raise ValueError("The Odds API не вернул корректный JSON.") from None


class OddsHTTPError(ValueError):
    def __init__(self, status, *, quota_exceeded=False):
        super().__init__(f"The Odds API вернул HTTP {status}. Проверьте доступ и лимит запросов.")
        self.status = status
        self.quota_exceeded = quota_exceeded


def http_failure(status, body):
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        payload = None
    return OddsHTTPError(status, quota_exceeded=isinstance(payload, dict)
                         and payload.get("error_code") == "OUT_OF_USAGE_CREDITS")


def kickoff(event):
    return datetime.fromisoformat(event["commence_time"].replace("Z", "+00:00"))


BASE_MARKETS = "totals,alternate_totals,team_totals,alternate_team_totals,btts"
ADDITIONAL_TOTALS = {
    "totals_h1": "half1", "alternate_totals_h1": "half1",
    "totals_h2": "half2", "alternate_totals_h2": "half2",
    "alternate_totals_corners": "corners", "alternate_totals_cards": "yellow",
}
HANDICAPS = {"spreads", "alternate_spreads", "draw_no_bet"}
LEAGUE_MARKETS = "h2h,totals,spreads"
EXTRA_MARKETS = (set(BASE_MARKETS.split(",")) | HANDICAPS | ADDITIONAL_TOTALS.keys()
                 ) - {"totals", "spreads"}
LEAGUE_ODDS_TTL = 3600
league_locks = defaultdict(Lock)
league_cache = {}


def league_odds(sport, regions, api_key):
    with league_locks[sport, regions]:
        expires, cached_key, events, error = league_cache.get((sport, regions), (0, None, None, None))
        if cached_key != api_key or monotonic() >= expires:
            events, error = None, None
            try:
                events = request_json(f"{API}/{sport}/odds", {
                    "apiKey": api_key, "regions": regions, "oddsFormat": "decimal",
                    "markets": LEAGUE_MARKETS,
                })
                if not isinstance(events, list):
                    raise ValueError("The Odds API не вернул список матчей.")
            except (OSError, ValueError) as failure:
                error = failure
            ttl = LEAGUE_ODDS_TTL if error is None else 300
            league_cache[sport, regions] = monotonic() + ttl, api_key, events, error
        if error is not None:
            if isinstance(error, OddsHTTPError):
                raise OddsHTTPError(error.status, quota_exceeded=error.quota_exceeded)
            raise ValueError(str(error))
        return events


def fetch_totals(day, home, away, regions, bookmaker=None, *,
                 competition=COMPETITIONS["epl"], expanded=False, batch=False, extras_only=False,
                 include_cards=True, requested_markets=None):
    api_key = os.environ.get("ODDS_API_KEY")
    if not api_key:
        raise ValueError("Для загрузки коэффициентов задайте переменную окружения ODDS_API_KEY.")
    now = datetime.now(timezone.utc)
    local = ZoneInfo(competition.timezone)
    api = f"{API}/{competition.sport}/events"
    if day < now.astimezone(local).date():
        raise ValueError("Загрузка коэффициентов доступна только для предстоящих матчей.")
    def normalize(name):
        if competition == COMPETITIONS["epl"] and name_key(team_name(name)) not in NAMES:
            return team_key(name)
        return club_key(name)
    events = (league_odds(competition.sport, regions, api_key) if batch
              else request_json(api, {"apiKey": api_key}))
    matches = [
        event for event in events
        if normalize(event["home_team"]) == normalize(home)
        and normalize(event["away_team"]) == normalize(away)
        and kickoff(event) > now
        and kickoff(event).astimezone(local).date() == day
    ]
    if not matches:
        return
    if len(matches) != 1:
        raise ValueError("The Odds API вернул несколько событий для указанного матча.")
    source = {"bookmakers": bookmaker} if bookmaker else {"regions": regions}
    markets = BASE_MARKETS
    if expanded:
        requested = EXTRA_MARKETS if extras_only else EXTRA_MARKETS | {"totals", "spreads"}
        if requested_markets is not None:
            requested = requested.intersection(requested_markets)
        if not include_cards:
            requested = requested - {"alternate_totals_cards"}
        markets = ",".join(sorted(requested))
    event = matches[0] if batch else request_json(f"{api}/{matches[0]['id']}/odds", {
        "apiKey": api_key,
        **source,
        "oddsFormat": "decimal",
        "markets": markets,
    })
    if kickoff(event) <= datetime.now(timezone.utc):
        return
    yield from event_markets(event, home, away, normalize, expanded=expanded, batch=batch)


def event_markets(event, home, away, normalize=club_key, *, expanded=False, batch=False):
    teams = {normalize(home): "home", normalize(away): "away"}
    for bookmaker in event.get("bookmakers", []):
        for market in bookmaker.get("markets", []):
            key = market["key"]
            updated = market.get("last_update")
            if batch and not updated:
                updated = bookmaker.get("last_update")
            if key == "h2h":
                outcomes = market.get("outcomes", [])
                side_map = {normalize(home): "H", normalize(away): "A", normalize("Draw"): "D"}
                offers = {side_map.get(normalize(outcome.get("name") or "")): outcome.get("price")
                          for outcome in outcomes}
                if offers.keys() == {"H", "D", "A"}:
                    for side, price in offers.items():
                        if valid_price(price):
                            yield side, price, bookmaker["title"], updated
                continue
            for outcome in market.get("outcomes", []):
                name = outcome.get("name")
                point = outcome.get("point")
                price = outcome.get("price")
                if not valid_price(price):
                    continue
                if key == "btts":
                    if name in {"Yes", "No"}:
                        yield f"btts_{name.lower()}", price, bookmaker["title"], updated
                    continue
                if (expanded or batch) and key in HANDICAPS:
                    side = teams.get(normalize(name or ""))
                    point = 0 if key == "draw_no_bet" else point
                    if not side or not valid_point(point):
                        continue
                    label = f"handicap_{side}_{point or 0:g}"
                else:
                    if name not in {"Over", "Under"} or not valid_point(point) or point < 0:
                        continue
                    description = outcome.get("description") or ""
                    side = "total"
                    if key in {"team_totals", "alternate_team_totals"}:
                        side = teams.get(normalize(description))
                    elif expanded and key in ADDITIONAL_TOTALS:
                        side = ADDITIONAL_TOTALS[key]
                        if side == "yellow":
                            # Общий рынок карточек может учитывать удаления или очки.
                            labels = (description, market.get("description") or "", market.get("name") or "")
                            if not any(label.strip().casefold() in {
                                "yellow cards", "total yellow cards", "yellow cards only"
                            } for label in labels):
                                continue
                    elif key not in {"totals", "alternate_totals"}:
                        continue
                    if not side:
                        continue
                    label = f"{side}_{name.lower()}_{point:g}"
                yield label, price, bookmaker["title"], updated


def valid_price(price):
    return isinstance(price, (int, float)) and math.isfinite(price) and price > 1


def valid_point(point):
    return isinstance(point, (int, float)) and math.isfinite(point) and (4.0 * point).is_integer()
