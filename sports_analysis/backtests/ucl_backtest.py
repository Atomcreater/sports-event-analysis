"""Проверка моделей ЛЧ по сезонам. Протоколы ESPN попадают в признаки только после матча."""
import argparse
from collections import defaultdict, deque
from datetime import date
from itertools import groupby
from math import exp
from pathlib import Path
from statistics import fmean

from sports_analysis.football.clubs import club_key
from sports_analysis.football import epl
from sports_analysis.football.ucl_archive import ARCHIVE, archive_index

SHOT_FEATURES = ("удары в створ сверх ожидания", "удары в створ, допущенные соперником сверх ожидания")
SQUAD_FEATURES = ("атака с игроками стартового состава", "оборона соперника с игроками стартового состава")


class RecentShots:
    def __init__(self):
        self.teams = defaultdict(lambda: deque(maxlen=5))
        self.players = defaultdict(lambda: deque(maxlen=10))

    def record(self, day, home, away, elo_gap):
        if home["shots"] is None or away["shots"] is None:
            return
        # Отталкиваемся от оценки силы соперника до игры.
        gap = max(-0.9, min(0.9, 0.14 * (elo_gap + 0.6)))
        home_residual = home["shots"] - 4.2 * exp(gap)
        away_residual = away["shots"] - 4.2 * exp(-gap)
        for side, attack, defence in ((home, home_residual, away_residual), (away, away_residual, home_residual)):
            row = (day, attack, defence)
            self.teams[side["team"]].append(row)
            for player in side["starters"]:
                self.players[side["team"], player].append(row)

    def feature(self, team, offset, day, starters):
        recent = [row for row in self.teams[team] if 0 < (day - row[0]).days <= 180]
        shot = sum(row[offset] for row in recent) / (3 + len(recent))
        if starters:
            # Усредняем историю игроков, чтобы одна игра не определяла эффект всего состава.
            player_rows = ([row for row in self.players[team, player] if 0 < (day - row[0]).days <= 365]
                           for player in starters)
            squad = fmean(sum(row[offset] for row in played) / (5 + len(played)) for played in player_rows)
        else:
            squad = 0.0
        return shot, squad, len(recent)


def build_rows(matches, archive):
    history = RecentShots()
    rows, _ = epl.observations(matches)
    for day, games in groupby(rows, key=lambda row: row[0].day):
        pending = []
        for match, h, a in games:
            home, away = club_key(match.home), club_key(match.away)
            saved = archive.get((day.isoformat(), home, away))
            if saved is not None and [side["goals"] for side in saved["teams"]] == [match.hg, match.ag]:
                sources = saved["teams"]
                pending.append((*sources, h[1]))
            else:
                sources = ({}, {})
            hs, asc = (side.get("starters", []) for side in sources)
            hgf, hxa, hcount = history.feature(home, 1, day, hs)
            hga, hxd, _ = history.feature(home, 2, day, hs)
            agf, axa, acount = history.feature(away, 1, day, asc)
            aga, axd, _ = history.feature(away, 2, day, asc)
            yield (match, h + (hgf, aga, hxa, axd), a + (agf, hga, axa, hxd),
                   min(hcount, acount) >= 2, bool(hs and asc))
        for home, away, gap in pending:
            history.record(day, home, away, gap)


def score(match, rates, home_favorite):
    p = epl.prematch_probabilities("ucl", *rates)
    outcome = "H" if match.hg > match.ag else "A" if match.hg < match.ag else "D"
    total = match.hg + match.ag
    goals = match.hg - match.ag if home_favorite else match.ag - match.hg
    key = "handicap_home_-2.5" if home_favorite else "handicap_away_-2.5"
    quoted, _ = epl.quoted_probabilities(p, [(key, 2.0, "", "")], *rates)
    return (
        epl.logloss(p[outcome]),
        epl.logloss(p["total_under_2.5" if total < 3 else "total_over_2.5"]),
        epl.logloss(p["total_under_3.5" if total < 4 else "total_over_3.5"]),
        (quoted[key] - (goals >= 3)) ** 2,
        epl.logloss(p["btts_yes" if match.hg and match.ag else "btts_no"]),
        fmean(epl.logloss(p[f"{side}_{'over' if goals > 1 else 'under'}_1.5"])
              for side, goals in (("home", match.hg), ("away", match.ag))),
    )


def compare(matches, archive, seasons):
    rows = list(build_rows(matches, archive))
    for season in seasons:
        train = [row for row in rows if matches[0].season < row[0].season < season]
        test = [row for row in rows if row[0].season == season]
        reports = defaultdict(list)
        models = []
        for label, names, use_shots, use_xi in (
            ("текущая базовая", epl.FEATURES, False, False),
            ("удары", epl.FEATURES + SHOT_FEATURES, True, False),
            ("удары и состав", epl.FEATURES + SHOT_FEATURES + SQUAD_FEATURES, True, True),
        ):
            n = len(names)
            model = epl.fit([(m, h[:n], a[:n]) for m, h, a, _, _ in train], names)
            models.append((model, n, use_shots, use_xi, label))
        for match, h, a, shots, xi in test:
            base, n, *_ = models[0]
            baseline = epl.goal_rate(base, h[:n])[0], epl.goal_rate(base, a[:n])[0]
            for model, n, use_shots, use_xi, label in models:
                rates = ((epl.goal_rate(model, h[:n])[0], epl.goal_rate(model, a[:n])[0])
                         if (not use_shots or shots) and (not use_xi or xi) else baseline)
                reports[label].append(score(match, rates, baseline[0] >= baseline[1]))
        print(f"{season}/{season+1} · {len(test)} матчей · пригодная история ударов "
              f"{sum(row[-2] for row in test)}, ещё и составы {sum(row[-2] and row[-1] for row in test)}")
        for _, _, _, _, label in models:
            print(f"{label}: " + " / ".join(f"{fmean(values):.4f}" for values in zip(*reports[label])))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=ARCHIVE.parent)
    parser.add_argument("--archive", type=Path, default=ARCHIVE)
    parser.add_argument("--before", type=date.fromisoformat, required=True)
    parser.add_argument("seasons", nargs="+", type=int)
    args = parser.parse_args()
    archive = archive_index(args.archive, args.archive.stat().st_mtime_ns)
    matches = [match for match in epl.load(args.data, "UCL") if match.day < args.before]
    print("1X2 / ТБ-ТМ 2,5 / ТБ-ТМ 3,5 / фора −2,5 фаворита / обе забьют / ИТ 1,5")
    print("Log loss для всех рынков, Brier для форы. Меньше — лучше.")
    compare(matches, archive, args.seasons)
