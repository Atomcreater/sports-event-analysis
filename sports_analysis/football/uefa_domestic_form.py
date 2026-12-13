"""Domestic form adjustment for Champions League score forecasts."""
from bisect import bisect_left
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, datetime
from types import SimpleNamespace
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
import math
import re

from sports_analysis.football.clubs import club_key

LEAGUES = ("epl", "bundesliga", "laliga", "serie-a", "ligue-1", "rpl")
FEATURES = ("недавняя разница голов в национальной лиге",
            "недавняя разница голов соперника в национальной лиге")
WEIGHT = .25


def index(groups):
    history = defaultdict(list)
    for games in groups:
        for game in games:
            difference = game.hg - game.ag
            history[club_key(game.home)].append((game.day, difference))
            history[club_key(game.away)].append((game.day, -difference))
    return {team: sorted(results) for team, results in history.items()}


def recent_form(history, team, day):
    results = history.get(club_key(team), ())
    end = bisect_left(results, (day,))
    scores = [difference for played, difference in results[max(end - 5, 0):end]
              if (day - played).days <= 60]
    return (sum(scores) / (len(scores) + 3), len(scores))


def blend_rates(home, away, domestic_home, domestic_away):
    new_home = math.exp((1 - WEIGHT) * math.log(home) + WEIGHT * math.log(domestic_home))
    new_away = math.exp((1 - WEIGHT) * math.log(away) + WEIGHT * math.log(domestic_away))
    total = home + away
    new_home *= total / (new_home + new_away)
    return new_home, total - new_home


def domestic_results(schedule, team_id, kickoff, day, *, all_competitions=False):
    local = ZoneInfo("Europe/Zurich")
    leagues = defaultdict(dict)
    if str(schedule.get("team", {}).get("id")) != team_id:
        return leagues
    for event in schedule.get("events", []):
        try:
            start = datetime.fromisoformat(event["date"])
            played = start.astimezone(local).date()
            comp = event["competitions"][0]
            if (start >= kickoff or not 0 < (day - played).days <= 60 or
                    comp["status"]["type"]["name"] != "STATUS_FULL_TIME"):
                continue
            home, away = comp["competitors"]
            ids = (str(home["id"]), str(away["id"]))
            if ids.count(team_id) != 1:
                continue
            scores = [side["score"] for side in (home, away)]
            reference = urlsplit(scores[0]["$ref"]).path
            code = r"(?:[a-z]{3}\.(?!friendly)[a-z0-9_]+|uefa\.[a-z_]+)" if all_competitions else r"[a-z]{3}\.1"
            league = re.search(r"/leagues/(" + code + r")/events/" + re.escape(str(event["id"])) + r"/", reference)
            if league is None:
                continue
            goals = [score["value"] for score in scores]
            if any(type(goal) not in (int, float) or not 0 <= goal <= 99 or int(goal) != goal for goal in goals):
                continue
            difference = int(goals[ids.index(team_id)] - goals[1 - ids.index(team_id)])
            result = (played, difference, event["season"]["displayName"])
            if all_competitions:
                own = ids.index(team_id)
                opponent = (home, away)[1 - own]["team"]["displayName"]
                result += (opponent, int(goals[own]), int(goals[1 - own]))
            leagues[league[1]][event["id"]] = result
        except (KeyError, ValueError, TypeError, IndexError, AttributeError):
            continue
    return leagues


def external_form(args, missing, *, all_competitions=False):
    from sports_analysis.telegram.bot_assistant import choose_domestic_league
    from sports_analysis.odds.espn_odds import match_summary, team_schedule

    try:
        summary = match_summary(getattr(args, "league", "ucl"), args.event_id)
        match = next(comp for comp in summary["header"]["competitions"]
                     if str(comp["id"]) == args.event_id)
        ids = {club_key(side["team"]["displayName"]): str(side["team"]["id"])
               for side in match["competitors"]}
    except (OSError, ValueError, TypeError, KeyError, StopIteration):
        return {}

    def collect(team):
        team_id = ids.get(club_key(team), "")
        if not team_id.isascii() or not team_id.isdigit():
            return None
        leagues = defaultdict(dict)
        years = range(args.date.year, args.date.year - (2 if args.date.month <= 8 else 1), -1)
        for year in years:
            try:
                schedule = team_schedule(team_id, year)
            except (OSError, ValueError, TypeError, KeyError):
                continue
            for league, events in domestic_results(schedule, team_id, args.kickoff, args.date,
                                                    all_competitions=all_competitions).items():
                leagues[league].update(events)
        if not leagues:
            return None
        if all_competitions:
            return [game for events in leagues.values() for game in events.values()]
        candidates = {}
        for league, matches in leagues.items():
            last_day, _, name = max(matches.values())
            candidates[league] = {"name": name, "last_match": last_day.isoformat(), "matches": len(matches)}
        try:
            selected = choose_domestic_league(team, candidates)
        except (OSError, ValueError, TypeError, KeyError):
            selected = ""
        if len(leagues) == 1:
            selected = next(iter(leagues))
        if selected not in candidates:
            return None
        games = sorted((played, difference) for played, difference, _ in leagues[selected].values())
        return games, candidates[selected]["name"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        return {team: data for team, data in zip(missing, pool.map(collect, missing)) if data is not None}


def all_match_history(root, domestic, rows, teams, external, league="ucl"):
    from sports_analysis.football.epl import load
    from sports_analysis.football.competitions import DOMESTIC_CUPS

    tournament_names = {"ucl": "Лига чемпионов", "uel": "Лига Европы", "uecl": "Лига конференций"}
    groups = {"Национальная лига": domestic, tournament_names[league]: [m for m, _, _ in rows]}
    for key, name in tournament_names.items():
        if key == league:
            continue
        try:
            groups[name] = load(root / key, key.upper())
        except (OSError, ValueError):
            pass
    for key, cup in DOMESTIC_CUPS.items():
        try:
            with (root / "cups" / f"{key}.csv").open(encoding="utf-8") as stream:
                groups[cup.name] = [SimpleNamespace(day=date.fromisoformat(r["date"]),
                                                    home=r["home"], away=r["away"],
                                                    hg=int(r["hg"]), ag=int(r["ag"]))
                                    for r in csv.DictReader(stream)]
        except (OSError, ValueError, KeyError):
            continue
    records = defaultdict(dict)
    for league, matches in groups.items():
        for game in matches:
            for team, opponent, gf, ga in ((game.home, game.away, game.hg, game.ag),
                                            (game.away, game.home, game.ag, game.hg)):
                records[club_key(team)][game.day, club_key(opponent)] = (game.day, gf-ga, league, opponent, gf, ga)
    history = {team: sorted((row[0], row[1]) for row in games.values()) for team, games in records.items()}
    for team in teams:
        for row in external.get(team, []):
            records[club_key(team)][row[0], club_key(row[3])] = row
    return history, records


def adjust(args, rows, home_features, away_features, rates):
    from sports_analysis.football.epl import COMPETITIONS, download_results, fit, goal_rate, load, merge_recent_results, parse_matches, season_training

    root = args.data.parent
    archives = {}
    teams = {club_key(args.home), club_key(args.away)}
    relevant = []
    for league in LEAGUES:
        directory = root if league == "epl" else root / league
        comp = COMPETITIONS[league]
        try:
            games = load(directory, comp.division)
        except (OSError, ValueError):
            continue
        archives[league] = games
        active = {club_key(team) for game in games if 0 < (args.date - game.day).days <= 60
                  for team in (game.home, game.away)}
        if active & teams:
            relevant.append(league)
    if getattr(args, "refresh", False) and relevant:
        def refresh(league):
            games = archives[league]
            comp = COMPETITIONS[league]
            local_day = args.kickoff.astimezone(ZoneInfo(comp.timezone)).date()
            season = local_day.year - (local_day.month < (7 if league == "rpl" else 8))
            try:
                fresh = download_results(comp, season)
                new = parse_matches(fresh.decode("utf-8-sig").splitlines(), season, comp.division)
            except (OSError, ValueError):
                new = []
            merged = {(game.day, game.home, game.away): game for game in (*games, *new)}
            request = SimpleNamespace(league=league, date=local_day, kickoff=args.kickoff)
            return merge_recent_results(request, list(merged.values()), comp)

        with ThreadPoolExecutor(max_workers=2) as pool:
            archives.update(zip(relevant, pool.map(refresh, relevant)))

    domestic = index(archives.values())
    teams = (args.home, args.away)
    missing = [team for team in teams if not recent_form(domestic, team, args.date)[1]]
    external = (external_form(args, missing)
                if missing and getattr(args, "refresh", False) and getattr(args, "event_id", None)
                else {})
    current = domestic | {club_key(team): games for team, (games, _) in external.items()}
    home, home_count = recent_form(current, args.home, args.date)
    away, away_count = recent_form(current, args.away, args.date)
    note = "Форма в национальных лигах · " + " · ".join(
        f"{team}: {count} игр" + (f" ({external[team][1]}, ESPN)" if team in external else "")
        for team, count in zip(teams, (home_count, away_count)))
    worldwide = (external_form(args, teams, all_competitions=True)
                 if getattr(args, "refresh", False) and getattr(args, "event_id", None) else {})
    all_history, records = all_match_history(root, (m for games in archives.values() for m in games),
                                            rows, teams, worldwide, getattr(args, "league", "ucl"))
    details = ["\nПоследние матчи во всех турнирах"]
    for team in teams:
        latest = sorted((row for row in records[club_key(team)].values()
                         if 0 < (args.date - row[0]).days <= 60), reverse=True)[:5]
        text = " · ".join(f"{day:%d.%m} {gf}:{ga} с {opponent} ({league})"
                          for day, _, league, opponent, gf, ga in latest)
        details.append(f"{team} — {text or 'нет подтверждённых результатов'}.")
    features = FEATURES
    if not home_count or not away_count:
        recent = {club_key(team): sorted((row[0], row[1]) for row in records[club_key(team)].values())
                  for team in teams}
        (home, home_count), (away, away_count) = (recent_form(recent, team, args.date) for team in teams)
        if not home_count or not away_count:
            return rates, "\n".join([note + ". Для поправки нужны результаты обеих команд.", *details])
        domestic = all_history
        features = ("недавняя разница голов во всех турнирах", "недавняя разница голов соперника во всех турнирах")
        note += f". Для поправки взяты матчи всех турниров · {home_count} и {away_count}."
    samples = []
    for match, h, a in rows:
        x, _ = recent_form(domestic, match.home, match.day)
        y, _ = recent_form(domestic, match.away, match.day)
        samples.append((match, h + (x, y), a + (y, x)))
    from sports_analysis.football.epl import FEATURES as BASE_FEATURES
    through = args.train_through if args.train_through is not None else rows[-1][0].season
    model = fit(season_training(samples, through), BASE_FEATURES + features)
    forecast = (goal_rate(model, home_features + (home, away))[0],
                goal_rate(model, away_features + (away, home))[0])
    return blend_rates(*rates, *forecast), "\n".join([note.rstrip(".") + ". Применена поправка на форму.", *details])
