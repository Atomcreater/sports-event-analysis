"""Поправка тотала ЛЧ по матчам, сыгранным близким составом."""
from collections import defaultdict, deque
from functools import lru_cache
from math import exp
from statistics import fmean

from sports_analysis.football.clubs import club_key
from sports_analysis.football.ucl_archive import ARCHIVE, archive_index


@lru_cache(maxsize=3)
def team_history(day, version):
    from sports_analysis.football.epl import load, observations

    archive = archive_index(ARCHIVE, version)
    rows, _ = observations(load(ARCHIVE.parent, "UCL"), before=day)
    history = defaultdict(lambda: deque(maxlen=12))
    for match, features, _ in rows:
        first, second = map(club_key, (match.home, match.away))
        record = archive.get((match.day.isoformat(), first, second))
        if not record:
            continue
        home, away = record["teams"]
        if (home["goals"], away["goals"]) != (match.hg, match.ag):
            continue
        gap = max(-.9, min(.9, .22 * (features[1] + .6)))
        hg = match.hg - 1.6 * exp(gap)
        ag = match.ag - 1.6 * exp(-gap)
        history[first].append((match.day, frozenset(home["starters"]), hg, ag))
        history[second].append((match.day, frozenset(away["starters"]), ag, hg))
    return history


def impact(history, players, day):
    comparable = [(len(xi & players) / 11, gf, ga) for played, xi, gf, ga in history
                  if 0 < (day - played).days <= 365 and len(xi) == 11]
    if len(comparable) < 3 or len(players) < 5:
        return None
    weight = 2 + sum(overlap for overlap, *_ in comparable)
    attack = fmean(gf for _, gf, _ in comparable)
    defence = fmean(ga for _, _, ga in comparable)
    return (sum(overlap * (gf - attack) for overlap, gf, _ in comparable) / weight,
            sum(overlap * (ga - defence) for overlap, _, ga in comparable) / weight)


def adjusted_total(day, rates, squads):
    from sports_analysis.football.epl import prematch_probabilities

    try:
        history = team_history(day, ARCHIVE.stat().st_mtime_ns)
    except (OSError, ValueError, KeyError):
        return None
    sides = [impact(history.get(club_key(team["team"]), ()), set(team.get("player_ids", [])), day)
             for team in squads["teams"]]
    if len(sides) != 2 or any(side is None for side in sides):
        return None
    (ha, hd), (aa, ad) = sides
    # Полный состав проверен на истории; для ожидаемого ослабляем эффект
    # пропорционально доле однозначно сопоставленных игроков.
    weight = .25 * min(len(team["player_ids"]) for team in squads["teams"]) / 11
    home, away = rates
    p = prematch_probabilities("ucl", home * exp(weight * (ha + ad)), away * exp(weight * (aa + hd)))
    base = prematch_probabilities("ucl", home, away)
    over = min(base["total_over_2.5"], max(base["total_over_4.5"], p["total_over_3.5"]))
    return {"total_over_3.5": over, "total_under_3.5": 1 - over}
