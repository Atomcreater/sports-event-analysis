"""Предматчевые котировки на основное время КХЛ и НХЛ."""

import json
import math
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from threading import Lock
from zoneinfo import ZoneInfo
from urllib.parse import urlencode

from sports_analysis.odds.bookmaker_odds import kickoff, request_json
from sports_analysis.football.competitions import name_key

ENV_KEY = "OWLS_INSIGHT_API_KEY"
FREE_ENV_KEY = "API_SPORTS_KEY"
FREE_URL = "https://v1.hockey.api-sports.io/"
LEAGUE_IDS = {"khl": 35, "nhl": 57}
MSK = ZoneInfo("Europe/Moscow")
GAMES_LOCK = Lock()
NHL_EVENTS = "https://api.the-odds-api.com/v4/sports/icehockey_nhl/events"
NHL_EVENTS_LOCK = Lock()


class HockeyOddsError(ValueError):
    pass

URL = "https://api.owlsinsight.com/api/v1/khl/odds?books=pinnacle&alternates=true"

TEAM_ALIASES = {
    "авангард": "Omsk|Avangard|Avangard Omsk|Omsk Avangard",
    "автомобилист": "Yekaterinburg|Avtomobilist|Avtomobilist Yekaterinburg|Avtomobilist Ekaterinburg|Yekaterinburg Avtomobilist",
    "адмирал": "Vladivostok|Admiral|Admiral Vladivostok|Vladivostok Admiral",
    "акбарс": "Bars Kazan|Ak Bars|Ak Bars Kazan|Kazan Ak Bars",
    "амур": "Khabarovsk|Amur|Amur Khabarovsk|Khabarovsk Amur",
    "барыс": "Barys|Barys Astana|Astana Barys",
    "динамом": "Динамо Москва|Dynamo Moscow|Dynamo Moskva|Dinamo Moscow|HC Dynamo Moscow|Dynamo M",
    "динамомн": "Динамо Минск|Dinamo Minsk|Dynamo Minsk|HC Dinamo Minsk|Dinamo Mn",
    "лада": "Lada|Lada Togliatti|Lada Tolyatti|HC Lada Togliatti",
    "локомотив": "Lokomotiv|Lokomotiv Yaroslavl|Yaroslavl Lokomotiv",
    "металлургмг": "Металлург Магнитогорск|Magnitogorsk|Metallurg Magnitogorsk|Magnitogorsk Metallurg|Metallurg Mg",
    "нефтехимик": "Niznekamsk|Nizhnekamsk|Neftekhimik|Neftekhimik Nizhnekamsk|Nizhnekamsk Neftekhimik",
    "салаватюлаев": "Salavat Ufa|Salavat Yulaev|Salavat Yulaev Ufa|Ufa Salavat Yulaev",
    "северсталь": "Cherepovets|Severstal|Severstal Cherepovets|Cherepovets Severstal",
    "сибирь": "Novosibirsk|Sibir|Sibir Novosibirsk|HC Sibir Novosibirsk|Novosibirsk Sibir",
    "ска": "SKA|SKA St Petersburg|SKA Saint Petersburg|SKA St. Petersburg",
    "хксочи": "HC Sochi|Sochi|Sochi HC|Сочи",
    "спартак": "Spartak|Spartak Moscow|HC Spartak Moscow",
    "торпедо": "Nizhny Novgorod|Nizhniy Novgorod|Torpedo|Torpedo Nizhny Novgorod|Torpedo NN",
    "трактор": "Chelyabinsk|Tractor Chelyabinsk|Traktor|Traktor Chelyabinsk|Chelyabinsk Traktor",
    "цска": "CSKA|CSKA Moscow|CSKA Moskva|HC CSKA Moscow",
    "шанхайскиедраконы": "Shanghai|Shanghai Dragons|Shanghai Dragon|Kunlun Red Star|Шанхай Дрэгонс|Драконы",
}


def normalize(name):
    if re.search("[а-яё]", name.casefold()):
        return "".join(char for char in name.casefold() if char.isalnum())
    return name_key(name)


TEAM_KEYS = {normalize(alias): team for team, aliases in TEAM_ALIASES.items()
             for alias in (team, *aliases.split("|"))}


def team_key(name):
    key = normalize(name)
    return TEAM_KEYS.get(key, key)


@lru_cache(maxsize=3)
def board(token, minute):
    if not re.fullmatch(r"owlsinsight_[a-fA-F0-9]{64}", token):
        raise ValueError("Неверный формат ключа Owls Insight.")
    # Заголовок с ключом передаётся через stdin.
    config = f'url = "{URL}"\nheader = "Authorization: Bearer {token}"\n'
    response = subprocess.run(
        ["curl", "--disable", "--silent", "--fail", "--max-time", "12", "--config", "-"],
        input=config, text=True, capture_output=True, check=True,
    )
    payload = json.loads(response.stdout)
    if not payload.get("success") or payload.get("meta", {}).get("freshness", {}).get("stale"):
        raise ValueError("Свежие котировки КХЛ недоступны.")
    return payload["data"].get("pinnacle", [])


def decimal_price(price):
    if isinstance(price, (int, float)):
        if price <= -100:
            return 1 + 100 / -price
        if price >= 100:
            return 1 + price / 100
    return None


def market_point(value, *, total=False):
    if (type(value) in (float, int) and math.isfinite(value) and float(value * 4).is_integer()
            and (not total or value >= 0)):
        return value or 0
    return None


def total_key(side, point):
    if point == 5.5:
        return side
    return f"total_{side}_{point:g}"


def exact_prices(events, game, now):
    home, away = team_key(game.home), team_key(game.away)
    candidates = []
    for event in events:
        if (team_key(event["home_team"]), team_key(event["away_team"])) != (home, away):
            continue
        start = datetime.fromisoformat(event["commence_time"].replace("Z", "+00:00"))
        if now < start and abs(start - game.start) <= timedelta(minutes=15):
            candidates.append(event)
    if len(candidates) != 1:
        return {}

    prices = {}
    teams = {home: "home", away: "away"}
    for book in candidates[0]["bookmakers"]:
        if book["key"] != "pinnacle":
            continue
        for market in book["markets"]:
            if market.get("suspended"):
                continue
            for outcome in market["outcomes"]:
                if outcome.get("suspended"):
                    continue
                name = outcome["name"]
                side = teams.get(team_key(name))
                kind = market["key"]
                if kind == "regulation_h2h":
                    selection = "draw" if name.casefold() == "draw" else side
                    price = decimal_price(outcome.get("price"))
                    if selection and price:
                        prices[selection] = price
                elif kind == "regulation_totals" and name.casefold() in {"over", "under"}:
                    for line in (outcome, *outcome.get("alternateLines", [])):
                        price = decimal_price(line.get("price"))
                        point = market_point(line.get("point"), total=True)
                        if point is not None and price and not line.get("suspended"):
                            prices[total_key(name.casefold(), point)] = price
                elif kind == "regulation_spreads" and side:
                    for line in (outcome, *outcome.get("alternateLines", [])):
                        price = decimal_price(line.get("price"))
                        point = market_point(line.get("point"))
                        if point is not None and price and not line.get("suspended"):
                            prices[side, point] = price
    return prices


def owls_match_prices(game):
    token = os.environ.get(ENV_KEY)
    if not token:
        return {}, "Коэффициенты КХЛ появятся после настройки ключа API‑SPORTS."
    try:
        prices = exact_prices(board(token, int(time.monotonic() // 45)), game, datetime.now(timezone.utc))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return {}, "Котировки КХЛ временно недоступны."
    if prices:
        return {key: (price, "Pinnacle") for key, price in prices.items()}, "Коэффициенты Pinnacle · основное время."
    return {}, "У Pinnacle пока нет котировок на эти линии."


@lru_cache(maxsize=24)
def free_request(token, route, query, minute):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", token):
        raise ValueError("Неверный формат ключа API-SPORTS.")
    url = f"{FREE_URL}{route}?{urlencode(query)}"
    config = f'url = "{url}"\nheader = "x-apisports-key: {token}"\n'
    response = subprocess.run(
        ["curl", "--disable", "--silent", "--max-time", "12", "--write-out", "\n%{http_code}", "--config", "-"],
        input=config, text=True, capture_output=True, check=True,
    )
    body, _, code = response.stdout.rpartition("\n")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    errors = payload.get("errors") or {}
    if isinstance(errors, dict):
        if route == "games" and "plan" in errors:
            raise HockeyOddsError("API‑SPORTS: бесплатный тариф не отдаёт расписание на эту дату.")
        if "requests" in errors or "rateLimit" in errors or code == "429":
            raise HockeyOddsError("API‑SPORTS: достигнут лимит запросов.")
    if code != "200" or errors or "response" not in payload:
        raise HockeyOddsError("API‑SPORTS временно не отдал данные.")
    return payload["response"]


@lru_cache(maxsize=12)
def free_games(token, day, minute):
    try:
        return free_request(token, "games", (("date", day),), minute), None
    except HockeyOddsError as error:
        if "бесплатный тариф" in str(error):
            return [], str(error)
        raise


def free_event_id(games, game, now, *, historical=False):
    league_id = LEAGUE_IDS[game.league]
    home_name, away_name = game.odds_teams if game.league == "nhl" else (game.home, game.away)
    home, away = team_key(home_name), team_key(away_name)
    candidates, shifted = [], []
    for event in games:
        status = event["status"]["short"]
        allowed = {"FT", "AOT", "AP"} if historical else {"NS"}
        if event["league"]["id"] != league_id or status not in allowed:
            continue
        teams = event["teams"]
        pair = tuple(team_key(teams[side]["name"]) for side in ("home", "away"))
        start = datetime.fromisoformat(event["date"])
        if pair != (home, away) or (not historical and now >= min(start, game.start)):
            continue
        difference = abs(start - game.start)
        if difference <= timedelta(minutes=15):
            candidates.append(event["id"])
        elif (game.league == "khl" and not historical and difference <= timedelta(minutes=30)
              and start.astimezone(MSK).date() == game.start.astimezone(MSK).date()):
            shifted.append(event["id"])
    if not candidates and len(shifted) == 1:
        return shifted[0]
    return candidates[0] if len(candidates) == 1 else None


def free_prices(bundles, game_id, league_id):
    prices = {}
    def add(key, price, book):
        if price > prices.get(key, (0, ""))[0]:
            prices[key] = price, book

    for bundle in bundles:
        if bundle["game"]["id"] != game_id or bundle["league"]["id"] != league_id:
            continue
        for book in bundle["bookmakers"]:
            name = "Pinnacle" if book["name"] == "Pncl" else book["name"]
            for bet in book["bets"]:
                market = bet["name"]
                if market not in {"3Way Result", "Over/Under (Reg Time)", "Asian Handicap (Reg Time)"}:
                    continue
                lines = {}
                for offer in bet["values"]:
                    try:
                        price = float(offer["odd"])
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(price) and price > 1:
                        lines[offer["value"]] = price
                if market == "3Way Result":
                    for label in ("Home", "Draw", "Away"):
                        if label in lines:
                            add(label.lower(), lines[label], name)
                elif market == "Over/Under (Reg Time)":
                    for label, price in lines.items():
                        match = re.fullmatch(r"(Over|Under) (\d+(?:\.\d+)?)", label)
                        if match and (point := market_point(float(match[2]), total=True)) is not None:
                            add(total_key(match[1].lower(), point), price, name)
                else:
                    # API-SPORTS labels both outcomes with the home handicap.
                    pairs = {}
                    for label, price in lines.items():
                        match = re.fullmatch(r"(Home|Away) ([+-]?\d+(?:\.\d+)?)", label)
                        if match and (point := market_point(float(match[2]))) is not None:
                            pairs.setdefault(point, {})[match[1]] = price
                    for point, pair in pairs.items():
                        if pair.keys() == {"Home", "Away"}:
                            add(("home", point), pair["Home"], name)
                            add(("away", -point), pair["Away"], name)
    return prices


@lru_cache(maxsize=3)
def nhl_events(token, bucket):
    return request_json(NHL_EVENTS, {"apiKey": token})


def nhl_regulation_prices(game, now):
    token = os.environ.get("ODDS_API_KEY")
    if not token:
        return {}, "Резервный источник The Odds API требует настройки."
    home, away = map(team_key, game.odds_teams)
    try:
        with NHL_EVENTS_LOCK:
            events = nhl_events(token, int(time.monotonic() // 90))
        matches = [event for event in events
                   if (team_key(event["home_team"]), team_key(event["away_team"])) == (home, away)
                   and abs(kickoff(event) - game.start) <= timedelta(minutes=15)
                   and now < min(kickoff(event), game.start)]
        if len(matches) != 1:
            return {}, "The Odds API не нашёл однозначного матча НХЛ."
        event = request_json(f"{NHL_EVENTS}/{matches[0]['id']}/odds",
                             {"apiKey": token, "regions": "eu", "markets": "h2h_3_way", "oddsFormat": "decimal"})
        if datetime.now(timezone.utc) >= min(kickoff(event), game.start):
            return {}, "Матч НХЛ уже начался."
        prices = {}
        names = {home: "home", away: "away", "draw": "draw", "tie": "draw"}
        for bookmaker in event.get("bookmakers", []):
            for market in bookmaker.get("markets", []):
                if market["key"] != "h2h_3_way":
                    continue
                offers = {}
                for row in market["outcomes"]:
                    side = names.get(team_key(row["name"]))
                    price = row["price"]
                    if side and isinstance(price, (float, int)) and math.isfinite(price) and price > 1:
                        offers[side] = price
                if offers.keys() != {"home", "draw", "away"}:
                    continue
                for side, price in offers.items():
                    if price > prices.get(side, (0, ""))[0]:
                        prices[side] = (price, f"{bookmaker['title']} / The Odds API")
        if prices:
            return prices, "Резервный источник The Odds API · исход 1X2 за 60 минут."
        return {}, "В The Odds API пока нет линии 1X2 на основное время."
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return {}, "Резервные котировки The Odds API временно недоступны."


def match_prices(game):
    free_key = os.environ.get(FREE_ENV_KEY)
    now = datetime.now(timezone.utc)
    prices = {}
    if free_key:
        try:
            minute = int(time.monotonic() // 300)
            day = game.start.astimezone(timezone.utc).date().isoformat()
            with GAMES_LOCK:
                games, failure = free_games(free_key, day, minute)
            if failure is not None:
                raise HockeyOddsError(failure)
            ident = free_event_id(games, game, now)
            if ident is not None:
                bundles = free_request(free_key, "odds", (("game", ident),), minute)
                prices = free_prices(bundles, ident, LEAGUE_IDS[game.league])
                if prices and game.league == "nhl" and {"home", "draw", "away"} <= prices.keys():
                    return prices, "Коэффициенты API‑SPORTS · основное время."
                failure = "У API‑SPORTS пока нет котировок на основное время."
            else:
                failure = "Матч не сопоставился с расписанием API‑SPORTS."
        except HockeyOddsError as error:
            failure = str(error)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            failure = "Котировки API‑SPORTS временно недоступны."
    else:
        failure = "Коэффициенты появятся после настройки ключа API‑SPORTS."
    if game.league == "nhl":
        extra, note = nhl_regulation_prices(game, now)
    elif os.environ.get(ENV_KEY):
        extra, note = owls_match_prices(game)
    else:
        extra, note = {}, ""
    if prices:
        for key, quote in extra.items():
            if quote[0] > prices.get(key, (0, ""))[0]:
                prices[key] = quote
        source = "Коэффициенты API‑SPORTS · основное время."
        return prices, f"{source} {note}" if extra else source
    return extra, note if extra else " ".join(filter(None, (failure, note)))
