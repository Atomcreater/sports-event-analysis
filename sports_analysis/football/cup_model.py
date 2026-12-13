"""Предматчевая модель счёта в основное время для национальных кубков."""
import csv
import json
import math
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

from sports_analysis.football.clubs import club_key
from sports_analysis.football.competitions import COMPETITIONS, DOMESTIC_CUPS
from sports_analysis.football.epl import load, parse_matches
from sports_analysis.football.match_context import download


LOWER_DIVISIONS = {
    "epl": ("E1", "E2", "E3", "EC"),
    "bundesliga": ("D2",),
    "laliga": ("SP2",),
    "serie-a": ("I2",),
    "ligue-1": ("F2",),
}

# Подбор по Кубку Англии до сезона 2024/25 для пар с известными дивизионами.
DIVISION_GAP = {"fa-cup": 0.24}


@dataclass(frozen=True)
class Result:
    day: date
    home: str
    away: str
    hg: int
    ag: int
    tier: int = 0
    neutral: bool = False


def espn_result(event, local):
    comp = event["competitions"][0]
    status = comp["status"]["type"]["name"]
    if status not in {"STATUS_FULL_TIME", "STATUS_FINAL_AET", "STATUS_FINAL_PEN"}:
        return None
    sides = {side["homeAway"]: side for side in comp["competitors"]}
    home, away = sides["home"], sides["away"]
    scores = (int(home["score"]), int(away["score"]))
    if status != "STATUS_FULL_TIME":
        ids = (home["team"]["id"], away["team"]["id"])
        goals = Counter()
        regulation = Counter()
        for play in comp.get("details", ()):
            if play.get("scoringPlay") and not play.get("shootout"):
                team = play["team"]["id"]
                minute = re.match(r"\d+", play["clock"]["displayValue"])
                if team not in ids or not minute:
                    return None
                goals[team] += 1
                if int(minute[0]) <= 90:
                    regulation[team] += 1
        if tuple(goals[team] for team in ids) != scores:
            return None
        scores = tuple(regulation[team] for team in ids)
        if scores[0] != scores[1]:
            return None
    day = datetime.fromisoformat(event["date"].replace("Z", "+00:00")).astimezone(local).date()
    return Result(day, home["team"]["displayName"], away["team"]["displayName"],
                  *scores, neutral=bool(comp.get("neutralSite")))


@lru_cache(maxsize=24)
def recent_cup_results(key, year, refresh_slot):
    cup = DOMESTIC_CUPS[key]
    local = ZoneInfo(COMPETITIONS[cup.league].timezone)
    url = (f"https://site.api.espn.com/apis/site/v2/sports/soccer/"
           f"{cup.scoreboard}/scoreboard?dates={year}&limit=1000")
    try:
        events = json.loads(download(url))["events"]
    except (OSError, ValueError, KeyError):
        return ()
    matches = []
    for event in events:
        try:
            if result := espn_result(event, local):
                matches.append(result)
        except (ValueError, KeyError, TypeError, IndexError):
            continue
    return tuple(matches)


@lru_cache(maxsize=40)
def recent_league_results(division, tier, season, refresh_slot):
    pair = f"{season % 100:02d}{(season + 1) % 100:02d}"
    url = f"https://www.football-data.co.uk/mmz4281/{pair}/{division}.csv"
    try:
        rows = download(url).decode("utf-8-sig").splitlines()
        return tuple(Result(m.day, m.home, m.away, m.hg, m.ag, tier=tier)
                     for m in parse_matches(rows, season, division))
    except (OSError, ValueError):
        return ()


def history(directory, key, day, *, refresh=False):
    cup = DOMESTIC_CUPS[key]
    league = COMPETITIONS[cup.league]
    top = directory if cup.league == "epl" else directory / cup.league
    path = directory / "cups"
    lower = tuple((division, tier) for tier, division in enumerate(LOWER_DIVISIONS[cup.league], 2))
    matches = [Result(m.day, m.home, m.away, m.hg, m.ag, tier=1)
               for m in load(top, league.division) if m.day < day]
    for stem, tier in (*lower, (key, 0)):
        with (path / f"{stem}.csv").open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream):
                match_day = date.fromisoformat(row["date"])
                if match_day < day:
                    matches.append(Result(match_day, row["home"], row["away"],
                                          int(row["hg"]), int(row["ag"]), tier,
                                          row.get("neutral") == "1"))
    if refresh:
        slot = int(time.time() // 900)
        season = day.year - (day.month < 7)
        with ThreadPoolExecutor(max_workers=6) as pool:
            updates = [pool.submit(recent_cup_results, key, day.year, slot)]
            updates.extend(pool.submit(recent_league_results, division, tier, season, slot)
                           for division, tier in ((league.division, 1), *lower))
            for task in updates:
                matches.extend(m for m in task.result() if m.day < day)
    unique = {(m.tier, m.day, club_key(m.home), club_key(m.away)): m for m in matches}
    return sorted(unique.values(), key=lambda m: (m.day, not m.tier))


class CupModel:
    def __init__(self, cup):
        self.division_gap = DIVISION_GAP.get(cup, 0.34)
        self.form = {}
        self.divisions = {}
        self.recent_games = {}

    def current_tier(self, team, day):
        stamp, tier = self.divisions.get(club_key(team), (date.min, None))
        season_start = date(day.year - (day.month < 7), 7, 1)
        return tier if stamp >= season_start else None

    def strength(self, key, day):
        # Априорная оценка для клубов, видимых только в кубке.
        last_league_game, tier = self.divisions.get(key, (day, 3))
        if (day - last_league_game).days > 730:
            tier = 3
        played, rating = self.form.get(key, (day, 0.0))
        return rating * (0.5 ** ((day - played).days / 365)) - self.division_gap * (tier - 1)

    def rates(self, day, home, away, neutral):
        gap = self.strength(home, day) - self.strength(away, day)
        advantage = 0.0 if neutral else 0.11
        return tuple(min(5.5, max(0.18, 1.4 * math.exp(adjustment)))
                     for adjustment in (gap + advantage, -gap - advantage))

    def update(self, match):
        home, away = club_key(match.home), club_key(match.away)
        if home == away:
            return
        if match.tier:
            for key in (home, away):
                self.divisions[key] = (match.day, match.tier)
        hg, ag = self.rates(match.day, home, away, match.neutral)
        change = 0.033 * ((match.hg - hg) - (match.ag - ag))
        change = min(0.16, max(-0.16, change))
        for key, adjustment in ((home, change), (away, -change)):
            prev_day, prior = self.form.get(key, (match.day, 0.0))
            decayed = prior * (0.5 ** ((match.day - prev_day).days / 365))
            self.form[key] = (match.day, min(0.65, max(-0.65, decayed + adjustment)))
            self.recent_games.setdefault(key, []).append(match)

    def forecast(self, day, home, away, neutral):
        home, away = club_key(home), club_key(away)
        if home == away or any(key not in self.form or (day - self.form[key][0]).days > 730
                               for key in (home, away)):
            return None
        return self.rates(day, home, away, neutral)
