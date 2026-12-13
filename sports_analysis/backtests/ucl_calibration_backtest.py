"""Chronological UCL comparison with league-phase position and cross-league form."""
import argparse
from collections import Counter, defaultdict
from datetime import date
from itertools import groupby
from math import exp, log
from statistics import fmean

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.football import epl
from sports_analysis.football import uefa_domestic_form as domestic
from sports_analysis.football.clubs import club_key

CONTEXT = ("межлиговый Elo", "разница мест в ЛЧ", "разница очков за игру в ЛЧ",
           "последний результат команды в ЛЧ", "последний результат соперника в ЛЧ",
           "форма команды в национальной лиге", "форма соперника в национальной лиге")
MARKETS = ("Победа фаворита", "Фаворит −1,5", "Андердог +1,5", "Фаворит −2,5")


def observations(matches, national, europa):
    fixtures = {(m.day, club_key(m.home), club_key(m.away)): (m, h, a)
                for m, h, a in epl.observations(matches)[0]}
    history = domestic.index(national)
    ratings, counts = defaultdict(lambda: 1500.), Counter()
    table, last = defaultdict(dict), {}
    others = [*europa, *(m for league in national for m in league)]
    timeline = sorted([*((m, True) for m in matches), *((m, False) for m in others)],
                      key=lambda row: row[0].day)
    for day, batch in groupby(timeline, key=lambda row: row[0].day):
        changes, standings = [], []
        for match, champions_league in batch:
            home, away = map(club_key, (match.home, match.away))
            gap = ratings[home] - ratings[away]
            actual = 1 if match.hg > match.ag else .5 if match.hg == match.ag else 0
            changes.append((home, away, 20 * (actual - 1 / (1 + 10 ** ((-60 - gap) / 400)))))
            if not champions_league:
                continue
            row = fixtures[day, home, away]
            previous = table[match.season] if day < date(match.season + 1, 2, 1) else {}
            places = 0.
            if home in previous and away in previous:
                order = [entry[:3] for entry in previous.values()]
                home_rank = sum(entry > previous[home][:3] for entry in order)
                away_rank = sum(entry > previous[away][:3] for entry in order)
                places = (away_rank - home_rank) / max(1, len(order) - 1)
            # One point per game of prior weight prevents the first round dominating the estimate.
            points = [(previous.get(team, (0, 0, 0, 0))[0] + 3)
                      / (previous.get(team, (0, 0, 0, 0))[3] + 3) for team in (home, away)]
            recent = [last.get((match.season, team), 0) for team in (home, away)]
            x, y = (domestic.recent_form(history, team, day)[0] for team in (home, away))
            _, h, a = row
            value = gap / 100 if min(counts[home], counts[away]) >= 5 else h[1]
            yield (match, h + (value, places, points[0] - points[1], *recent, x, y),
                   a + (-value, -places, points[1] - points[0], *recent[::-1], y, x),
                   min(counts["ucl", home], counts["ucl", away]) <= 8)
            standings.append((match, home, away, actual))
        for home, away, delta in changes:
            ratings[home] += delta
            ratings[away] -= delta
            counts.update((home, away))
        for match, home, away, actual in standings:
            for team, gf, ga, result in ((home, match.hg, match.ag, actual),
                                         (away, match.ag, match.hg, 1 - actual)):
                if day < date(match.season + 1, 2, 1):
                    pts, gd, goals, games = table[match.season].get(team, (0, 0, 0, 0))
                    table[match.season][team] = (pts + (3 if result == 1 else int(result == .5)),
                                                 gd + gf - ga, goals + gf, games + 1)
                last[match.season, team] = max(-3, min(3, gf - ga)) / 3
                counts["ucl", team] += 1


def forecast(rates, match, home_favorite):
    side = "home" if home_favorite else "away"
    keys = [f"handicap_{side}_-{line}.5" for line in (1, 2)]
    p, _ = epl.quoted_probabilities(epl.prematch_probabilities("ucl", *rates),
                                    [(key, 2., "", "") for key in keys], *rates, league="ucl")
    margin = (match.hg - match.ag) * (1 if home_favorite else -1)
    return ((p["H" if home_favorite else "A"], margin > 0),
            (p[keys[0]], margin >= 2), (1 - p[keys[0]], margin <= 1),
            (p[keys[1]], margin >= 3))


def calibrate(rows):
    def apply(p, scale, shift):
        p = min(.999999, max(.000001, p))
        return 1 / (1 + exp(-scale * log(p / (1 - p)) - shift))

    choices = [(s, k * .1) for s in (.7, .85, 1., 1.15) for k in range(-4, 5)]
    scale, shift = min(choices, key=lambda args: fmean(
        epl.logloss(q if won else 1 - q) for p, won in rows for q in (apply(p, *args),)))
    return lambda p: apply(p, scale, shift)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", type=date.fromisoformat, required=True)
    before = parser.parse_args().before
    root = PROJECT_ROOT / "data"
    matches = epl.load(root / "ucl", "UCL")
    national = [epl.load(root if league == "epl" else root / league, epl.COMPETITIONS[league].division)
                for league in domestic.LEAGUES]
    rows = list(observations(matches, national, epl.load(root / "uel", "UEL")))
    versions = defaultdict(list)
    for season in (2024, 2025, 2026):
        available = [row for row in rows if matches[0].season < row[0].season < season]
        n = len(epl.FEATURES)
        variants = {
            "База": tuple(range(n)),
            "Elo и форма в национальной лиге": (*range(n), n, n + 5, n + 6),
            "Таблица и форма": tuple(range(n + len(CONTEXT))),
        }
        names = epl.FEATURES + CONTEXT
        models = {}
        for label, columns in variants.items():
            samples = [(m, tuple(h[i] for i in columns), tuple(a[i] for i in columns))
                       for m, h, a, _ in available]
            models[label] = epl.fit(samples, tuple(names[i] for i in columns))
        for match, h, a, short in rows:
            if match.season != season or match.day >= before:
                continue
            rates = {label: tuple(epl.goal_rate(models[label], tuple(side[i] for i in columns))[0]
                                  for side in (h, a)) for label, columns in variants.items()}
            home_favorite = rates["База"][0] >= rates["База"][1]
            for label, rate in rates.items():
                versions[label].append((season, short, forecast(rate, match, home_favorite)))
    for label, games in versions.items():
        validation = [v for season, _, v in games if season == 2024]
        holdout = [(short, v) for season, short, v in games if season > 2024]
        print(label, "валидация", len(validation), "проверка", len(holdout))
        for index, name in enumerate(MARKETS):
            correction = calibrate([v[index] for v in validation])
            test = [v[index] for _, v in holdout]
            short = [v[index] for small, v in holdout if small]
            high = [(p, y) for p, y in test if .75 <= p <= .90]
            print(name, "Brier", round(fmean((p-y)**2 for p,y in test), 4),
                  "калибр.", round(fmean((correction(p)-y)**2 for p,y in test), 4),
                  "мало ЛЧ", len(short), round(fmean((p-y)**2 for p,y in short), 4),
                  "по сезонам", [round(fmean((v[index][0]-v[index][1])**2 for y,_,v in games if y == s),4)
                                    for s in (2025, 2026)],
                  "75–90", len(high), sum(y for _,y in high),
                  round(fmean(p for p,_ in high), 3) if high else None)


if __name__ == "__main__":
    main()
