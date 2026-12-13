"""Подтверждённые составы ESPN и предматчевые сводки UEFA."""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import lru_cache
from html import unescape
from zoneinfo import ZoneInfo

from sports_analysis.football.clubs import club_key
from sports_analysis.football.competitions import name_key
from sports_analysis.odds.espn_odds import match_summary, team_schedule
from sports_analysis.football.match_context import download

UEFA = "https://www.uefa.com"
LOCAL = ZoneInfo("Europe/Zurich")
TEAM_NAMES = {"Paris": "Paris Saint-Germain", "Leipzig": "RB Leipzig",
              "Slavia": "Slavia Prague", "Sporting": "Sporting CP", "Bayern": "Bayern Munich"}
SOURCE_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError)


def team_key(name):
    return club_key(TEAM_NAMES.get(name, name))


def plain(html):
    return unescape(re.sub(r"<[^>]*>", "", html)).replace("\ufeff", "").strip()


def preview_matches(html):
    matches = {}
    day, teams = "", {}
    for tag, content in re.findall(r"<(h3|h4|p)\b[^>]*>(.*?)</\1>", html, re.I | re.S):
        if tag.lower() == "h3":
            day, teams = plain(content), {}
        elif tag.lower() == "h4":
            title = re.sub(r"\s*\(\d{2}:\d{2}\)$", "", plain(content))
            names = tuple(map(team_key, title.split(" vs ")))
            teams = matches.setdefault((day, *names), {}) if len(names) == 2 else {}
        elif teams is not None and len(teams) < 2:
            parts = [plain(line).partition(":") for line in re.split(r"<br\s*/?>", content, flags=re.I)]
            label, _, names = parts[0]
            players = [name.strip().rstrip(".") for name in re.split(r"[,;]", names) if name.strip()]
            if len(players) == 11:
                status = {label.casefold(): value.strip() for label, _, value in parts[1:]}
                teams[team_key(label)] = {"players": players, "out": status.get("out"),
                                         "doubtful": status.get("doubtful")}
    return matches


@lru_cache(maxsize=6)
def uefa_preview(bucket, league="ucl"):
    section, slug = {"ucl": ("uefachampionsleague", "champions-league"),
                     "uel": ("uefaeuropaleague", "europa-league"),
                     "uecl": ("uefaconferenceleague", "conference-league")}[league]
    try:
        page = download(f"{UEFA}/{section}/").decode()
        paths = re.findall(
            rf'href="(/{section}/news/[^"/]*--{slug}-predicted-line-ups[^"/]*/)"', page)
        if paths:
            url = UEFA + paths[0]
            return url, preview_matches(download(url).decode())
    except SOURCE_ERRORS:
        pass
    return "", {}


def official_starters(summary, team_id):
    for side in summary.get("rosters", []):
        if str(side.get("team", {}).get("id")) != team_id:
            continue
        starters = {str(player["athlete"]["id"]): player["athlete"]["displayName"]
                    for player in side.get("roster", []) if player.get("starter") is True
                    and player.get("athlete", {}).get("id") and player["athlete"].get("displayName")}
        if len(starters) == 11:
            return starters
    return {}


def previous_starters(team_id, kickoff, league="ucl"):
    competition = {"ucl": "Champions League", "uel": "Europa League",
                   "uecl": "Conference League"}[league]
    year = kickoff.year - (kickoff.month < 8)
    try:
        schedule = team_schedule(team_id, year)
        games = [(datetime.fromisoformat(event["date"]), str(event["id"]))
                 for event in schedule.get("events", [])
                 if event.get("season", {}).get("displayName", "").endswith(competition)
                 and event["competitions"][0]["status"]["type"].get("completed")]
        prior = [(start, event_id) for start, event_id in games if start < kickoff]
        if prior:
            _, event_id = max(prior)
            return official_starters(match_summary(league, event_id), team_id)
    except SOURCE_ERRORS:
        pass
    return {}


def matched_players(players, previous):
    available = {player_id: name_key(name) for player_id, name in previous.items() if name_key(name)}
    shared = set()
    for name in players:
        key = name_key(name)
        if not key:
            continue
        matches = {player_id for player_id, item in available.items() if item == key or item.endswith(key)
                   or (len(key) > 1 and re.match(r"^\w\. ", name)
                       and item[0] == key[0] and item.endswith(key[1:]))}
        if len(matches) == 1:
            player_id = matches.pop()
            shared.add(player_id)
            available.pop(player_id)
    return shared


def match_context(game):
    league = getattr(game, "league", "ucl")
    day = game.start.astimezone(LOCAL).date()
    fixtures_key = (f"{day:%A} {day.day} {day:%B}", team_key(game.home), team_key(game.away))
    with ThreadPoolExecutor(max_workers=2) as pool:
        preview = pool.submit(uefa_preview, int(time.monotonic() // 300), league)
        try:
            summary = match_summary(league, game.id)
            match = next(comp for comp in summary["header"]["competitions"] if str(comp["id"]) == str(game.id))
            ids = {side["homeAway"]: str(side["team"]["id"]) for side in match["competitors"]}
        except (*SOURCE_ERRORS, StopIteration):
            summary, ids = {}, {}
        previous = {side: pool.submit(previous_starters, team_id, game.start, league)
                    for side, team_id in ids.items()}
        url, matches = preview.result()
        forecast = matches.get(fixtures_key, {})
        result = []
        for side, team in (("home", game.home), ("away", game.away)):
            expected = forecast.get(team_key(team), {})
            starters = official_starters(summary, ids.get(side))
            last = previous[side].result() if side in previous else {}
            players = list(starters.values()) or expected.get("players", [])
            matched = matched_players(players, last)
            out_names = [name.strip() for name in re.split(r",\s*(?![^()]*\))",
                         expected.get("out") or "") if name.strip()]
            unavailable = matched_players([name.split("(", 1)[0].strip() for name in out_names], last)
            result.append({"team": team, "players": players, "confirmed": bool(starters),
                           "out": expected.get("out"), "doubtful": expected.get("doubtful"),
                           "player_ids": sorted(starters or (matched - unavailable)),
                           "changes": 11 - len(starters.keys() & last.keys()) if starters and last else None,
                           "overlap": len(matched) if players and last and not starters else None})
    return {"teams": result, "source": url if forecast else ""}
