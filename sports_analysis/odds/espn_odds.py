"""Основные предматчевые котировки из карточки матча ESPN."""
import json
import re
import time
from datetime import datetime
from functools import lru_cache

from sports_analysis.odds.bookmaker_odds import valid_point
from sports_analysis.football.competitions import ESPN_LEAGUES
from sports_analysis.football.match_context import download

SOCCER_API = "https://site.api.espn.com/apis/site/v2/sports/soccer"


@lru_cache(maxsize=128)
def _summary(league, event_id, bucket):
    return fresh_summary(league, event_id)


def fresh_summary(league, event_id):
    return json.loads(download(f"{SOCCER_API}/{ESPN_LEAGUES[league]}/summary?event={event_id}"))


def team_schedule(team_id, season):
    return json.loads(download(f"{SOCCER_API}/all/teams/{team_id}/schedule?season={season}"))


def match_summary(league, event_id):
    return _summary(league, event_id, int(time.monotonic() // 120))


def decimal_price(value):
    raw = str(value).strip().upper().replace("−", "-")
    if raw in {"EVEN", "EVENS"}:
        return 2.0
    if not re.fullmatch(r"[+-]?[0-9]+(?:\.0+)?", raw):
        return None
    value = int(raw.partition(".")[0])
    if abs(value) < 100:
        return None
    return 1 + (value / 100 if value > 0 else 100 / -value)


def market_quote(row, market, side, stage):
    return ((row.get(market) or {}).get(side) or {}).get(stage) or {}


def match_competition(game, summary):
    matches = summary.get("header", {}).get("competitions") or []
    match = next((item for item in matches if str(item.get("id")) == str(game.id)), None)
    if not match or match.get("status", {}).get("type", {}).get("name") != "STATUS_SCHEDULED":
        return
    start = datetime.fromisoformat(match["date"])
    if start.tzinfo is None or start != game.start or datetime.now(start.tzinfo) >= start:
        return
    return match


def offers(game, summary):
    if match_competition(game, summary) is not None:
        yield from draftkings_quotes(summary, "close")


def draftkings_quotes(summary, stage, *, two_way=False):
    for row in summary.get("odds") or summary.get("pickcenter") or []:
        book = (row.get("provider") or {}).get("name", "")
        if book.casefold() != "draftkings":
            continue
        sides = (("home", "H"), ("away", "A")) if two_way else (("home", "H"), ("draw", "D"), ("away", "A"))
        outcome = {key: decimal_price(market_quote(row, "moneyline", side, stage).get("odds"))
                   for side, key in sides}
        if all(outcome.values()):
            for key, price in outcome.items():
                yield key, price

        for market, sides in (("pointSpread", ("home", "away")), ("total", ("over", "under"))):
            for side in sides:
                close = market_quote(row, market, side, stage)
                raw = str(close.get("line", "")).strip().lower().replace("−", "-")
                if market == "total":
                    if not raw.startswith(side[0]):
                        continue
                    raw = raw[1:].strip()
                try:
                    line = float(raw)
                except ValueError:
                    continue
                if not valid_point(line) or (market == "total" and line < 0):
                    continue
                price = decimal_price(close.get("odds"))
                if price is not None:
                    prefix = "handicap" if market == "pointSpread" else "total"
                    yield f"{prefix}_{side}_{line or 0:g}", price


def football_prices(game):
    return list(offers(game, match_summary(game.league, game.id)))
