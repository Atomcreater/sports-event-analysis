"""Live football state, conditional match probabilities and fresh odds."""
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import os
import re
import time

from sports_analysis.odds import bookmaker_odds as odds
from sports_analysis.football.clubs import club_key
from sports_analysis.football import epl

ACTIVE = {"STATUS_FIRST_HALF", "STATUS_SECOND_HALF", "STATUS_HALFTIME", "STATUS_IN_PROGRESS"}
REQUEST_MARKETS = "h2h,totals,spreads,btts,team_totals"
MAX_QUOTE_AGE = 45
SIGNAL_MIN_ODDS = 1.60
SIGNAL_MIN_PROBABILITY = .70


@dataclass(frozen=True)
class State:
    phase: str
    clock: str
    minute: int
    score: tuple[int, int]
    stats: tuple[dict, dict]

    def stat(self, name):
        return tuple(team.get(name) for team in self.stats)

    @property
    def can_price(self):
        return 0 < self.minute < 90 and self.stat("redCards") == (0, 0)


def parse_state(game, summary):
    match = next((row for row in summary.get("header", {}).get("competitions", [])
                  if str(row.get("id")) == str(game.id)), None)
    if not match:
        return None
    status = match["status"]
    phase = status["type"]["name"]
    if phase not in ACTIVE or status["type"].get("state") != "in" or status.get("period", 0) not in (1, 2):
        return None
    clock = str(status.get("displayClock", ""))
    parsed = re.fullmatch(r"(\d{1,2})(?:\s*\+\s*\d{1,2})?['’′]?", clock)
    if phase != "STATUS_HALFTIME" and parsed is None:
        return None
    minute = 45 if phase == "STATUS_HALFTIME" else int(parsed[1])
    teams = {row["homeAway"]: row for row in match["competitors"]}
    box = {str(row["team"]["id"]): row.get("statistics", [])
           for row in summary.get("boxscore", {}).get("teams", [])}
    scores, stats = [], []
    for side in ("home", "away"):
        row = teams.get(side, {})
        if not str(row.get("score", "")).isdigit():
            return None
        scores.append(int(row["score"]))
        stats.append({stat["name"]: int(stat["displayValue"])
                      for stat in box.get(str(row.get("id")), [])
                      if str(stat.get("displayValue", "")).isdigit()})
    return State(phase, clock if phase != "STATUS_HALFTIME" else "Перерыв", minute,
                 tuple(scores), tuple(stats))


def remaining_rates(state, prematch):
    elapsed = state.minute / 90
    rates = []
    for rate, shots in zip(prematch, state.stat("shotsOnTarget")):
        # A small adjustment for observed shots, with the prematch estimate as a prior.
        adjustment = 0 if shots is None else max(-.15, min(.15, .035 * (shots - 3 * rate * elapsed)))
        rates.append(rate * (1 - elapsed) * (1 + adjustment))
    return tuple(rates)


def live_probabilities(score, rates, quotes):
    values = dict.fromkeys(("H", "D", "A", "btts_yes", "btts_no"), 0.0)
    home, away = rates
    for h, hp in enumerate(epl.distribution(home), start=score[0]):
        for a, ap in enumerate(epl.distribution(away), start=score[1]):
            mass = hp * ap
            values["H" if h > a else "A" if h < a else "D"] += mass
            values["btts_yes" if h and a else "btts_no"] += mass
    return epl.quoted_probabilities(values, quotes, home, away, score=score)


def fresh_quotes(event, game, now, *, batch=False):
    for key, price, book, updated in odds.event_markets(
        event, game.home, game.away, expanded=True, batch=batch
    ):
        try:
            stamp = datetime.fromisoformat(updated)
            age = (now - stamp).total_seconds()
        except (ValueError, TypeError):
            continue
        if stamp >= odds.kickoff(event) and 0 <= age <= MAX_QUOTE_AGE:
            yield key, price, book, stamp


@lru_cache(maxsize=128)
def events(sport, bucket):
    return odds.request_json(f"{odds.API}/{sport}/events", {"apiKey": os.environ["ODDS_API_KEY"]})


@lru_cache(maxsize=128)
def price_event(sport, ident, bucket):
    try:
        payload = odds.request_json(f"{odds.API}/{sport}/events/{ident}/odds", {
            "apiKey": os.environ["ODDS_API_KEY"], "regions": "uk",
            "markets": REQUEST_MARKETS, "oddsFormat": "decimal",
        })
    except odds.OddsHTTPError as error:
        return None, ("Квота The Odds API исчерпана." if error.quota_exceeded
                      else "Источник отклонил запрос лайв-линии.")
    if str(payload.get("id")) != ident:
        return None, "Источник вернул другой матч."
    return payload, None


def live_event(game, sport):
    if not os.environ.get("ODDS_API_KEY"):
        return None, "Ключ The Odds API не настроен."
    now = datetime.now(timezone.utc)
    fixture = matching_event(game, events(sport, int(time.monotonic() // 90)), now)
    if fixture is None:
        return None, "Не найдена однозначная лайв-линия на матч."
    return price_event(sport, str(fixture["id"]), int(time.monotonic() // 30))


def matching_event(game, rows, now):
    matches = [event for event in rows
               if club_key(event["home_team"]) == club_key(game.home)
               and club_key(event["away_team"]) == club_key(game.away)
               and abs((odds.kickoff(event) - game.start).total_seconds()) <= 600
               and odds.kickoff(event) < now]
    return matches[0] if len(matches) == 1 else None


def recent_goal(summary, now):
    for event in summary.get("keyEvents", []):
        if not event.get("scoringPlay"):
            continue
        try:
            stamp = datetime.fromisoformat(event.get("wallclock", ""))
            age = (now - stamp).total_seconds()
        except (ValueError, TypeError):
            continue
        if -10 <= age < 60:
            return True
    return False


def best_live_pick(state, rates, quotes, *, signal=False):
    quotes = list(quotes)
    values, settlement = live_probabilities(state.score, rates, quotes)
    quotes = [quote for quote in quotes if 0 < values.get(quote[0], 0) < .999999]
    candidates = epl.market_candidates(values, quotes, epl.DEFAULT_MIN_EV, settlement)
    if signal:
        # Split-stake lines have partial wins, so their probability is not comparable.
        candidates = [pick for pick in candidates if float(pick["odds"]) >= SIGNAL_MIN_ODDS
                      and pick["probability"] >= SIGNAL_MIN_PROBABILITY
                      and (not (line := epl.total_line(pick["key"])) or line[2] % 2 == 0)]
    if not candidates:
        return None, bool(quotes)
    pick = max(candidates, key=lambda row: epl.pick_priority(row["probability"], float(row["odds"])))
    offer = max((quote for quote in quotes if quote[0] == pick["key"]), key=lambda quote: (quote[1], quote[3]))
    return (pick, offer[2], offer[3]), True
