"""Межлиговый рейтинг для команд с короткой историей в ЛЧ."""
from collections import Counter, defaultdict
from itertools import groupby

from sports_analysis.football.clubs import club_key
from sports_analysis.football.competitions import UEFA_CLUB_LEAGUES
from sports_analysis.football.uefa_domestic_form import LEAGUES


def forecast(data, day, home, away, rows, home_features, away_features, *, league="ucl"):
    from sports_analysis.football.epl import COMPETITIONS, FEATURES, fit, goal_rate, load, probabilities, season_training

    teams = tuple(map(club_key, (home, away)))
    recent = Counter(club_key(team) for match, _, _ in rows for team in (match.home, match.away))
    if min(recent[team] for team in teams) > 8:
        return None

    archive = []
    for source in (*LEAGUES, *UEFA_CLUB_LEAGUES):
        if source == league:
            continue
        directory = data if source == "epl" else data / source
        try:
            archive.extend((match, None) for match in load(directory, COMPETITIONS[source].division)
                           if match.day < day)
        except (OSError, ValueError):
            continue
    archive.extend((match, (h, a)) for match, h, a in rows)
    archive.sort(key=lambda row: row[0].day)
    ratings = defaultdict(lambda: 1500.)
    played = Counter()
    samples = []
    for _, daily in groupby(archive, key=lambda row: row[0].day):
        changes = []
        for match, pair in daily:
            first, second = map(club_key, (match.home, match.away))
            gap = ratings[first] - ratings[second]
            if pair:
                h, a = pair
                value = gap / 100 if min(played[first], played[second]) >= 5 else h[1]
                samples.append((match, h + (value,), a + (-value,)))
            expected = 1 / (1 + 10 ** ((-60 - gap) / 400))
            actual = 1 if match.hg > match.ag else .5 if match.hg == match.ag else 0
            changes.append((first, second, 20 * (actual - expected)))
        for first, second, change in changes:
            ratings[first] += change
            ratings[second] -= change
            played.update((first, second))
    first, second = teams
    if min(played[first], played[second]) < 5:
        return None
    samples.sort(key=lambda row: row[0].day)
    model = fit(season_training(samples, rows[-1][0].season), FEATURES + ("Elo лиг и еврокубков",))
    gap = (ratings[first] - ratings[second]) / 100
    p = probabilities(goal_rate(model, home_features + (gap,))[0],
                      goal_rate(model, away_features + (-gap,))[0])
    return {key: p[key] for key in ("H", "D", "A")}


def apply_outcomes(p, outcomes):
    p.update(outcomes)
    p["handicap_home_-0.5"] = outcomes["H"]
    p["handicap_away_-0.5"] = outcomes["A"]
    p["handicap_home_0.5"] = 1 - outcomes["A"]
    p["handicap_away_0.5"] = 1 - outcomes["H"]
