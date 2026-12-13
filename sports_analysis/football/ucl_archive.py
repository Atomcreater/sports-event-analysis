"""Локальный архив протоколов ЛЧ из ESPN для проверки модели."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
import json
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.football.clubs import club_key
from sports_analysis.football.competitions import ESPN_LEAGUES, UEFA_CLUB_LEAGUES
from sports_analysis.odds.espn_odds import SOCCER_API, fresh_summary
from sports_analysis.football.match_context import download
from sports_analysis.football.ucl_lineups import official_starters

ARCHIVE = PROJECT_ROOT / "data" / "ucl" / "match-stats.json"
LOCAL = ZoneInfo("Europe/Zurich")
ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError)


@lru_cache(maxsize=4)
def archive_index(path, version):
    rows = json.loads(path.read_text(encoding="utf-8"))
    return {(r["day"], *[side["team"] for side in r["teams"]]): r
            for r in rows.values()}


@dataclass(frozen=True)
class CornerMatch:
    day: date
    home: str
    away: str
    corner_counts: tuple[int, int]


def corner_history(path, before):
    try:
        rows = archive_index(path, path.stat().st_mtime_ns)
        limit = date(before.year - (before.month < 8) - 1, 8, 1)
        matches = []
        for (day, home, away), row in rows.items():
            played = date.fromisoformat(day)
            counts = tuple(side["corners"] for side in row["teams"])
            if limit <= played < before and None not in counts:
                matches.append(CornerMatch(played, home, away, counts))
        return sorted(matches, key=lambda match: match.day)
    except ERRORS:
        return []


def fixtures(year, league="ucl"):
    payload = json.loads(download(f"{SOCCER_API}/{ESPN_LEAGUES[league]}/scoreboard?dates={year}&limit=400"))
    return [(event["id"], stamp.year - (stamp.month < 8)) for event in payload["events"]
            if event["competitions"][0]["status"]["type"]["name"] == "STATUS_FULL_TIME"
            for stamp in [datetime.fromisoformat(event["date"]).astimezone(LOCAL)]]


def parse_summary(summary, event_id):
    fixture = next((match for match in summary["header"]["competitions"]
                    if str(match.get("id")) == str(event_id)), None)
    if not fixture or fixture["status"]["type"]["name"] != "STATUS_FULL_TIME":
        return None
    kickoff = datetime.fromisoformat(fixture["date"]).astimezone(LOCAL)
    teams = {side["homeAway"]: side for side in fixture["competitors"]}
    box = {str(side["team"]["id"]): side.get("statistics", [])
           for side in summary.get("boxscore", {}).get("teams", [])}
    row = {"day": kickoff.date().isoformat(), "kickoff": kickoff.isoformat(), "teams": []}
    for location in ("home", "away"):
        side = teams[location]
        team = side["team"]
        team_id = str(team["id"])
        stats = {value["name"]: value.get("displayValue", "") for value in box.get(team_id, [])}
        shots = stats.get("shotsOnTarget", "")
        corners = stats.get("wonCorners", "")
        row["teams"].append({
            "team": club_key(team["displayName"]), "goals": int(side["score"]),
            "shots": int(shots) if str(shots).isdigit() else None,
            "corners": int(corners) if str(corners).isdigit() else None,
            "starters": list(official_starters(summary, team_id)),
        })
    return row


def collect(seasons, archive, league="ucl"):
    rows = json.loads(archive.read_text()) if archive.exists() else {}
    years = sorted(set(seasons) | {season + 1 for season in seasons})
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = dict.fromkeys(event_id for events in pool.map(fixtures, years, [league] * len(years))
                            for event_id, season in events if season in seasons)
    pending = [event_id for event_id in ids if event_id not in rows]
    print(f"ESPN · {len(ids)} завершённых матчей, {len(pending)} протоколов к загрузке.", flush=True)

    def fetch(event_id):
        try:
            return event_id, parse_summary(fresh_summary(league, event_id), event_id)
        except ERRORS:
            return event_id, None

    with ThreadPoolExecutor(max_workers=6) as pool:
        for index, (event_id, record) in enumerate(pool.map(fetch, pending), 1):
            if record:
                rows[event_id] = record
            if index % 75 == 0:
                print(f"Проверено {index} из {len(pending)} протоколов.", flush=True)
    temp = archive.with_suffix(".tmp")
    temp.write_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    temp.replace(archive)
    print(f"В архиве {len(rows)} матчей.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seasons", nargs="+", type=int)
    parser.add_argument("--league", choices=UEFA_CLUB_LEAGUES, default="ucl")
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    collect(args.seasons, args.archive or ARCHIVE.parent.parent / args.league / ARCHIVE.name, args.league)
