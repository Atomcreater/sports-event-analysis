import argparse
import csv
import json
import math
import re
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from io import StringIO
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo
from statistics import fmean, pstdev

from sports_analysis.football.clubs import club_key, russian_name
from sports_analysis.football.competitions import COMPETITIONS, UEFA_CLUB_LEAGUES, espn_scoreboard, name_key, team_name, uefa_csv, uefa_history_csv
from sports_analysis.football import football_corners
from sports_analysis.football import match_context
from sports_analysis.common import selection
from sports_analysis.football import uefa_domestic_form

FEATURES = (
    "домашнее поле", "разница Elo",
    "голы команды за сезон", "голы, пропущенные соперником за сезон",
    "голы команды за 5 игр", "голы, пропущенные соперником за 5 игр",
    "удары команды в створ за 5 игр", "допущенные соперником удары в створ за 5 игр",
    "серия побед или поражений команды", "серия побед или поражений соперника",
    "разница в днях отдыха", "разница в числе игр АПЛ за 14 дней",
    "голы команды в очных встречах",
)
LABELS = {"H": "П1", "D": "Ничья", "A": "П2"}
BTTS_LABELS = {"btts_yes": "Обе забьют — да", "btts_no": "Обе забьют — нет"}
MIN_RECOMMENDED_ODDS = 1.40
MIN_RECOMMENDED_PROBABILITY = 0.55
DEFAULT_MIN_EV = 0.05


@dataclass(frozen=True)
class Match:
    day: date
    season: int
    home: str
    away: str
    hg: int
    ag: int
    hs: int | None
    ass: int | None
    odds_1x2: tuple | None
    odds_total: tuple | None
    first_half_goals: int | None = None
    corners: int | None = None
    yellow_cards: int | None = None
    live_kickoff: datetime | None = None
    corner_counts: tuple[int, int] | None = None


@dataclass(frozen=True)
class Result:
    day: date
    season: int
    opponent: str
    gf: int
    ga: int
    shots_for: int | None
    shots_against: int | None


def odds(row, keys):
    try:
        values = tuple(float(row[k]) for k in keys)
    except (KeyError, ValueError, TypeError):
        return None
    return values if all(math.isfinite(x) and x > 1 for x in values) else None


def combined_count(row, home, away):
    values = [row.get(key) for key in (home, away)]
    return sum(map(int, values)) if all(values) else None


def parse_matches(lines, season, division="E0"):
    reader = csv.DictReader(lines)
    required = {"Div", "Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG"}
    if not required <= set(reader.fieldnames or []):
        raise ValueError(f"{season}: в CSV отсутствуют обязательные колонки")
    matches = []
    for row in reader:
        if row["Div"] != division or not row["FTHG"] or not row["FTAG"]:
            continue
        fmt = "%d/%m/%Y" if len(row["Date"].split("/")[-1]) == 4 else "%d/%m/%y"
        day = datetime.strptime(row["Date"], fmt).date()
        if not date(season, 7, 1) <= day < date(season + 1, 9, 1):
            raise ValueError(f"{season}: дата {day} не соответствует сезону")
        shots = [int(row[k]) if row.get(k) else None for k in ("HST", "AST")]
        corner_counts = tuple(int(row[key]) for key in ("HC", "AC")) if row.get("HC") and row.get("AC") else None
        home, away = row["HomeTeam"], row["AwayTeam"]
        if division == "UECL":
            home, away = russian_name(home), russian_name(away)
        matches.append(Match(
            day, season, home, away, int(row["FTHG"]),
            int(row["FTAG"]), *shots, odds(row, ("AvgH", "AvgD", "AvgA")),
            odds(row, ("Avg>2.5", "Avg<2.5")),
            combined_count(row, "HTHG", "HTAG"),
            sum(corner_counts) if corner_counts is not None else None,
            combined_count(row, "HY", "AY"),
            corner_counts=corner_counts,
        ))
    if not matches:
        raise ValueError(f"{season}: в файле нет завершённых матчей турнира")
    return matches


def load(directory, division="E0"):
    matches = []
    for path in sorted(directory.glob("*.csv")):
        if re.fullmatch(r"20\d{2}", path.stem):
            with path.open(encoding="utf-8-sig", newline="") as handle:
                matches.extend(parse_matches(handle, int(path.stem), division))
    if not matches:
        raise ValueError("В каталоге нет CSV с именами вида 2025.csv. Сначала запустите fetch.")
    keys = {(m.season, m.day, m.home, m.away) for m in matches}
    if len(keys) != len(matches):
        raise ValueError("В архиве есть дубликаты матчей")
    return sorted(matches, key=lambda m: m.day)


def fetch(directory, first, last, competition=COMPETITIONS["epl"]):
    if not 2000 <= first <= last < 2099:
        raise ValueError("Укажите начальные годы сезонов в возрастающем порядке")
    directory.mkdir(parents=True, exist_ok=True)
    for year in range(first, last + 1):
        data = download_results(competition, year)
        rows = parse_matches(data.decode("utf-8-sig").splitlines(), year, competition.division)
        target = directory / f"{year}.csv"
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(data)
        temporary.replace(target)
        print(f"{target}: {len(rows)} завершённых матчей")


def download_results(competition, year):
    data = match_context.download(competition.results_url(year))
    if competition.division == "RUS":
        return rpl_results(data, year)
    if competition.uefa:
        convert = uefa_history_csv if year < 2026 or competition.division == "UECL" else uefa_csv
        return convert(data, competition.division)
    return data


def rpl_results(data, year):
    source = csv.DictReader(data.decode("utf-8-sig").splitlines())
    season = f"{year}/{year + 1}"
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(("Div", "Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG", "AvgH", "AvgD", "AvgA"))
    if year <= 2025:
        rows = [row for row in source if row["Season"] == season and row["HG"] and row["AG"]]
        rows.sort(key=lambda row: datetime.strptime(row["Date"], "%d/%m/%Y"))
        # В некоторых сезонах архив добавляет четыре стыковых матча после 30-го тура.
        if len(rows) == 244:
            rows = rows[:240]
        for row in rows:
            writer.writerow(("RUS", row["Date"], club_key(row["Home"]), club_key(row["Away"]),
                             row["HG"], row["AG"], row["AvgCH"], row["AvgCD"], row["AvgCA"]))
    else:
        for row in source:
            if row["season"] != season or row["status"] != "finished":
                continue
            kickoff = datetime.fromisoformat(row["date_msk"])
            writer.writerow(("RUS", kickoff.strftime("%d/%m/%Y"), club_key(row["home"]),
                             club_key(row["away"]), row["home_goals"], row["away_goals"]))
    return output.getvalue().encode()


def smoothed(rows, field, neutral, prior):
    values = [value for row in rows if (value := getattr(row, field)) is not None]
    return (sum(values) + prior * neutral) / (len(values) + prior)


def streak(rows):
    if not rows or rows[-1].gf == rows[-1].ga:
        return 0
    direction = 1 if rows[-1].gf > rows[-1].ga else -1
    count = 0
    for row in reversed(rows[-5:]):
        if (row.gf - row.ga) * direction <= 0:
            break
        count += direction
    return count


class History:
    def __init__(self):
        self.results = defaultdict(list)
        self.elo = defaultdict(lambda: 1500.0)
        self.season = None

    def begin_season(self, season):
        if self.season != season:
            for team, score in self.elo.items():
                self.elo[team] = 1500 + 0.8 * (score - 1500)
            self.season = season

    def features(self, team, opponent, day, home):
        own, rival = self.results[team], self.results[opponent]
        own_season = [r for r in own if r.season == self.season]
        rival_season = [r for r in rival if r.season == self.season]
        own_recent, rival_recent = own_season[-5:], rival_season[-5:]
        h2h = [r for r in own if r.opponent == opponent
               and r.season >= self.season - 2][-4:]

        def rest(rows):
            return min(14, (day - rows[-1].day).days) if rows else 7

        def load14(rows):
            return sum((day - r.day).days <= 14 for r in rows[-14:])

        return (
            float(home), (self.elo[team] - self.elo[opponent]) / 100,
            smoothed(own_season, "gf", 1.4, 5), smoothed(rival_season, "ga", 1.4, 5),
            smoothed(own_recent, "gf", 1.4, 2), smoothed(rival_recent, "ga", 1.4, 2),
            smoothed(own_recent, "shots_for", 4.2, 2),
            smoothed(rival_recent, "shots_against", 4.2, 2),
            streak(own_season), streak(rival_season), rest(own) - rest(rival),
            load14(own) - load14(rival), smoothed(h2h, "gf", 1.4, 5),
        )

    def pair(self, day, home, away):
        return self.features(home, away, day, True), self.features(away, home, day, False)

    def update(self, match):
        m = match
        expected = 1 / (1 + 10 ** ((self.elo[m.away] - self.elo[m.home] - 60) / 400))
        actual = 1 if m.hg > m.ag else 0.5 if m.hg == m.ag else 0
        delta = 20 * (actual - expected)
        self.elo[m.home] += delta
        self.elo[m.away] -= delta
        self.results[m.home].append(Result(m.day, m.season, m.away, m.hg, m.ag, m.hs, m.ass))
        self.results[m.away].append(Result(m.day, m.season, m.home, m.ag, m.hg, m.ass, m.hs))


def observations(matches, before=None):
    history = History()
    rows = []
    for day, group in groupby(matches, key=lambda m: m.day):
        if before is not None and day >= before:
            break
        daily = list(group)
        for m in daily:
            history.begin_season(m.season)
            rows.append((m, *history.pair(day, m.home, m.away)))
        for m in daily:
            history.update(m)
    return rows, history


def fit(rows, feature_names=FEATURES):
    pairs = [(h, m.hg) for m, h, _ in rows] + [(a, m.ag) for m, _, a in rows]
    if len(pairs) < 200:
        raise ValueError("Для обучения нужно хотя бы 100 матчей после первого сезона")
    columns = list(zip(*(x for x, _ in pairs)))
    means = [fmean(col) for col in columns]
    scales = [pstdev(col) or 1 for col in columns]
    design = [tuple((v - mu) / s for v, mu, s in zip(x, means, scales)) for x, _ in pairs]
    design = [[1.0] * len(pairs), *map(list, zip(*design))]
    y = [goals for _, goals in pairs]
    intercept = math.log(fmean(y))
    coef = [intercept] + [0.0] * len(feature_names)
    linear, rates = [intercept] * len(y), [math.exp(intercept)] * len(y)
    penalty = 0.02 * len(y)

    for _ in range(120):
        largest = 0
        for j, col in enumerate(design):
            ridge = penalty if j else 0
            gradient = sum(x * (p - actual) for x, p, actual in zip(col, rates, y)) + ridge * coef[j]
            curvature = sum(x * x * p for x, p in zip(col, rates)) + ridge
            change = max(-0.25, min(0.25, -gradient / curvature))
            coef[j] += change
            largest = max(largest, abs(change))
            linear = [eta + change * x for eta, x in zip(linear, col)]
            rates = [math.exp(eta) for eta in linear]
        if largest < 1e-7:
            break
    return {"features": list(feature_names), "means": means, "scales": scales, "coef": coef,
            "training_matches": len(rows),
            "last_training_date": max(m.day for m, *_ in rows).isoformat()}


def goal_rate(model, features):
    effects = [b * (value - mu) / s for b, value, mu, s in zip(
        model["coef"][1:], features, model["means"], model["scales"]
    )]
    rate = math.exp(model["coef"][0] + sum(effects))
    return rate, effects


def distribution(rate):
    probs = [math.exp(-rate)]
    for k in range(1, max(20, int(rate + 12 * math.sqrt(rate)) + 1)):
        probs.append(probs[-1] * rate / k)
    return probs


def probabilities(home, away):
    hp, ap = distribution(home), distribution(away)
    draw = sum(p * q for p, q in zip(hp, ap))
    cumulative = 0
    home_win = 0
    for k, prob in enumerate(hp):
        home_win += prob * cumulative
        if k < len(ap):
            cumulative += ap[k]
    values = {"H": home_win, "D": draw, "A": 1 - home_win - draw}
    for prefix, rate, bounds in (
        ("total", home + away, (1, 2, 3, 4)), ("home", home, (0, 1, 2)),
        ("away", away, (0, 1, 2)),
    ):
        mass = distribution(rate)
        for bound in bounds:
            under = sum(mass[:bound + 1])
            values[f"{prefix}_over_{bound}.5"] = 1 - under
            values[f"{prefix}_under_{bound}.5"] = under
    both_score = math.expm1(-home) * math.expm1(-away)
    values.update(btts_yes=both_score, btts_no=1 - both_score)
    return values


def prematch_probabilities(league, home, away):
    values = probabilities(home, away)
    if league == "ucl":
        # Log-odds intercept fitted on the 2024/25 and 2025/26 UCL replays.
        under = values["total_under_3.5"]
        weight = math.exp(-0.17)
        calibrated = weight * under / (1 - under + weight * under)
        values.update({"total_under_3.5": calibrated, "total_over_3.5": 1 - calibrated})
    return values


def season_training(rows, through):
    first = rows[0][0].season
    return [row for row in rows if first < row[0].season <= through]


def logloss(probability):
    return -math.log(max(1e-12, probability))


def no_vig(quotes):
    inverse = [1 / x for x in quotes]
    return [x / sum(inverse) for x in inverse]


def evaluate(rows, training, model):
    baseline = probabilities(fmean(m.hg for m, *_ in training), fmean(m.ag for m, *_ in training))
    metrics = defaultdict(list)
    for m, h, a in rows:
        p = probabilities(goal_rate(model, h)[0], goal_rate(model, a)[0])
        result = "H" if m.hg > m.ag else "A" if m.hg < m.ag else "D"
        total = "total_over_2.5" if m.hg + m.ag > 2.5 else "total_under_2.5"
        for suffix, key in (("1X2", result), ("Тотал 2.5", total)):
            metrics[f"{suffix} модель"].append(logloss(p[key]))
            metrics[f"{suffix} среднее лиги"].append(logloss(baseline[key]))
        for side, goals in (("home", m.hg), ("away", m.ag)):
            key = f"{side}_{'over' if goals > 1.5 else 'under'}_1.5"
            metrics[f"ИТ 1.5 ({side}) модель"].append(logloss(p[key]))
            metrics[f"ИТ 1.5 ({side}) среднее лиги"].append(logloss(baseline[key]))
        for suffix, quote, key, choices in (
            ("1X2", m.odds_1x2, result, ("H", "D", "A")),
            ("Тотал 2.5", m.odds_total, total, ("total_over_2.5", "total_under_2.5")),
        ):
            if quote:
                metrics[f"{suffix} рынок"].append(logloss(no_vig(quote)[choices.index(key)]))
                metrics[f"{suffix} модель на тех же матчах"].append(logloss(p[key]))
    return {key: {"log_loss": round(fmean(values), 5), "matches": len(values)}
            for key, values in metrics.items()}


def market_label(key):
    if key in LABELS:
        return LABELS[key]
    if key in BTTS_LABELS:
        return BTTS_LABELS[key]
    side, direction, line = key.split("_")
    if side == "handicap":
        team = "хозяев" if direction == "home" else "гостей"
        return f"Фора {team} ({float(line):+g})" if float(line) else f"Фора {team} (0)"
    market = MARKET_TOTALS[side]
    return f"{market} {'больше' if direction == 'over' else 'меньше'} {line}"


MARKET_TOTALS = {
    "total": "Тотал", "home": "ИТ хозяев", "away": "ИТ гостей",
    "half1": "Тотал первого тайма", "half2": "Тотал второго тайма",
    "corners": "Тотал угловых", "yellow": "Тотал жёлтых карточек",
}


def total_line(key):
    parts = key.split("_")
    if len(parts) != 3:
        return None
    side, direction, line = parts
    if side == "handicap":
        if direction not in {"home", "away"}:
            return None
    elif side not in MARKET_TOTALS or direction not in {"over", "under"}:
        return None
    try:
        point = float(line)
    except ValueError:
        return None
    quarters = point * 4
    if not math.isfinite(quarters) or (side != "handicap" and quarters < 0) or not quarters.is_integer():
        return None
    return side, direction, int(quarters)


def supported_handicap(key):
    if not key.startswith("handicap_"):
        return True
    line = total_line(key)
    return line is not None and line[2] % 2 == 0


def second_half_goals(match):
    return (match.hg + match.ag - match.first_half_goals
            if match.first_half_goals is not None else None)


def additional_distributions(args, matches):
    season = args.date.year - (args.date.month < 8)
    counts = {side: ([], [], []) for side in ("half1", "half2", "yellow")}
    history = [match for match in matches if available_before(args, match) and match.season >= season - 1]
    for match in history:
        values = (match.first_half_goals, second_half_goals(match), match.yellow_cards)
        for side, value in zip(counts, values):
            if value is None or value < 0:
                continue
            league, home, away = counts[side]
            league.append(value)
            if match.home == args.home:
                home.append(value)
            if match.away == args.away:
                away.append(value)

    distributions = {}
    for side, (league, home, away) in counts.items():
        if not league:
            continue
        recent = home[-10:] + away[-10:]
        mass = defaultdict(float)
        for value in league:
            mass[value] += 20 / len(league)
        for value in recent:
            mass[value] += 1
        distributions[side] = [(value, count / (20 + len(recent))) for value, count in mass.items()]
    corners = []
    if getattr(args, "league", None) in UEFA_CLUB_LEAGUES:
        from sports_analysis.football.ucl_archive import corner_history
        corners = football_corners.total_distribution(
            corner_history(args.data / "match-stats.json", args.date),
            club_key(args.home), club_key(args.away))
    if not corners:
        corners = football_corners.total_distribution(history, args.home, args.away)
    if corners:
        distributions["corners"] = corners
    return distributions


def quoted_probabilities(probabilities, quotes, home, away, extra=None, *, score=(0, 0), league=None):
    result = probabilities.copy()
    settlement = {}
    rates = {"total": home + away, "home": home, "away": away}
    scored = {"total": sum(score), "home": score[0], "away": score[1]}
    extra = extra or {}
    margin = None
    for key, _, _, _ in quotes:
        if key in result or not (line := total_line(key)):
            continue
        side, direction, quarters = line
        if side == "handicap":
            if margin is None:
                margin = defaultdict(float)
                for hg, hp in enumerate(distribution(home)):
                    for ag, ap in enumerate(distribution(away)):
                        margin[hg - ag + score[0] - score[1]] += hp * ap
            sign = 1 if direction == "home" else -1
            mass = [(sign * goals, p) for goals, p in margin.items()]
        elif side in rates:
            mass = list(enumerate(distribution(rates[side]), start=scored[side]))
        elif side in extra:
            mass = extra[side]
        else:
            continue
        legs = (quarters - 1, quarters + 1) if quarters % 2 else (quarters,)
        wins, losses = [], []
        for leg in legs:
            if side == "handicap":
                win = sum(p for value, p in mass if value * 4 + leg > 0)
                loss = sum(p for value, p in mass if value * 4 + leg < 0)
            else:
                below = sum(p for value, p in mass if value * 4 < leg)
                above = sum(p for value, p in mass if value * 4 > leg)
                win, loss = (above, below) if direction == "over" else (below, above)
            wins.append(win)
            losses.append(loss)
        if (league == "ucl" and score == (0, 0) and side == "handicap"
                and abs(quarters) == 10):
            favorite = "home" if home >= away else "away"
            opposite = direction != favorite
            if opposite == (quarters > 0):
                sign = 1 if favorite == "home" else -1
                p = losses[0] if opposite else wins[0]
                if 0 < p < 1:
                    # Калибровка на сезоне 2024/25, проверка на двух следующих сезонах.
                    adjusted = 1 / (1 + math.exp(0.2 - 0.7 * math.log(p / (1 - p))))
                    lower = sum(p for goals, p in margin.items() if sign * goals >= 4)
                    upper = sum(p for goals, p in margin.items() if sign * goals >= 2)
                    adjusted = min(upper, max(lower, adjusted))
                    wins = [1 - adjusted if opposite else adjusted]
                    losses = [1 - wins[0]]
        result[key] = max(wins)
        settlement[key] = (fmean(wins), fmean(losses))
    return result, settlement


def manual_quotes(entries, probabilities):
    seen = set()
    for entry in entries:
        key, sep, quote = entry.partition("=")
        if not sep or (key not in probabilities and not total_line(key)) or key in seen:
            raise ValueError(f"Ожидается уникальный рынок из списка прогнозов: {entry!r}")
        price = float(quote)
        if not math.isfinite(price) or price <= 1:
            raise ValueError("Десятичный коэффициент должен быть больше 1")
        seen.add(key)
        yield key, price, None, None


def market_quotes(args, probabilities):
    if not args.odds and (args.bookmakers or args.bookmaker or args.show_odds):
        from sports_analysis.odds.bookmaker_odds import fetch_totals

        return fetch_totals(args.date, args.home, args.away, args.bookmakers or "uk", args.bookmaker,
                            competition=COMPETITIONS[args.league])
    return manual_quotes(args.odds or [], probabilities)


def show_market_odds(probabilities, quotes):
    latest = {}
    for key, price, bookmaker, updated in quotes:
        if key not in probabilities or not (total_line(key) or key in BTTS_LABELS):
            continue
        if not math.isfinite(price) or price <= 1:
            continue
        pair = key, bookmaker or "Вручную"
        if pair not in latest or (updated or "") > (latest[pair][1] or ""):
            latest[pair] = price, updated
    if not latest:
        print("Нет котировок для тоталов и рынка «Обе забьют».")
        return
    order = {key: index for index, key in enumerate(probabilities)}
    for key, bookmaker in sorted(latest, key=lambda pair: (order[pair[0]], pair[1])):
        price, updated = latest[key, bookmaker]
        updated_label = f" | обновлено {updated}" if updated else ""
        print(f"{market_label(key)} | модель {probabilities[key]:.1%} | "
              f"{bookmaker} {price:.2f}{updated_label}")


def brief_recommendation(args):
    return args.report or (not args.show_odds and bool(
        args.bookmakers or args.bookmaker or (args.recommend_total and args.odds)
    ))


def market_candidates(probabilities, quotes, min_ev, settlement=None):
    settlement = settlement or {}
    candidates = []
    for key, price, _, _ in quotes:
        if (key not in probabilities or not supported_handicap(key)
                or not math.isfinite(price) or price < MIN_RECOMMENDED_ODDS):
            continue
        probability = probabilities[key]
        if probability < MIN_RECOMMENDED_PROBABILITY:
            continue
        win_weight, loss_weight = settlement.get(key, (probability, 1 - probability))
        edge = win_weight * (price - 1) - loss_weight
        if edge >= min_ev and (edge, probability) > (0.0, 0.0):
            candidates.append({"key": key, "odds": f"{price:.2f}", "label": market_label(key),
                               "probability": probability, "expected_value": edge})
    return candidates


def pick_priority(probability, odds):
    return probability, float(odds)


def recommend_market(args, probabilities, quotes, settlement=None):
    candidates = market_candidates(probabilities, quotes, args.min_ev, settlement)
    if getattr(args, "candidates_json", False):
        print("CANDIDATES_JSON " + json.dumps(candidates), file=sys.stderr)
    if not candidates:
        print("Пропуск")
        return

    best = max(candidates, key=lambda pick: pick_priority(pick["probability"], pick["odds"]))
    key, price = best["key"], float(best["odds"])
    if getattr(args, "pick_json", False):
        print("PICK_JSON " + json.dumps(best), file=sys.stderr)
    print(f"Рекомендация: {market_label(key)} | коэффициент {price:.2f} | "
          f"вероятность по модели {probabilities[key]:.1%}")


def balanced_match(home_rate, away_rate):
    return abs(home_rate - away_rate) <= 0.25


def match_report(args, matches, p, home_rate, away_rate, extra):
    balanced = getattr(args, "league", None) == "epl" and balanced_match(home_rate, away_rate)
    if args.odds or args.bookmakers or args.bookmaker:
        quotes = [quote for quote in market_quotes(args, p) if not balanced or quote[0] != "D"]
        quoted, settlement = quoted_probabilities(
            p, quotes, home_rate, away_rate, extra, league=getattr(args, "league", None))
        recommend_market(args, quoted, quotes, settlement)

    previous = [match for match in matches if available_before(args, match)]
    home_games = [match for match in previous if match.home == args.home][-6:]
    away_games = [match for match in previous if match.away == args.away][-6:]
    sample = list(dict.fromkeys(home_games + away_games))

    if args.league in UEFA_CLUB_LEAGUES:
        season = args.date.year - (args.date.month < 8)
        print("\nФорма в текущем турнире")
        if getattr(args, "uefa_archive_fallback", False):
            print("Основной источник результатов недоступен. Использован локальный архив с доступными обновлениями ESPN.")
        for team in (args.home, args.away):
            scores = [(m.hg, m.ag) if m.home == team else (m.ag, m.hg)
                      for m in previous if m.season == season and team in (m.home, m.away)]
            if not scores:
                print(f"{team} — нет завершённых матчей в текущем сезоне турнира.")
                continue
            wins = sum(for_goals > against for for_goals, against in scores)
            draws = sum(for_goals == against for for_goals, against in scores)
            goals_for, goals_against = map(sum, zip(*scores))
            print(f"{team} — игр {len(scores)}, В–Н–П {wins}–{draws}–{len(scores) - wins - draws}. "
                  f"Голы {goals_for}:{goals_against}.")

    def frequency(hits, games):
        return f"{hits} из {len(games)}" if games else "нет данных"

    print("\nНедавняя выборка — до шести домашних игр хозяев и шести выездных игр гостей.")
    home_wins = frequency(sum(m.hg > m.ag for m in home_games), home_games)
    away_wins = frequency(sum(m.ag > m.hg for m in away_games), away_games)
    print("\n1X2")
    print(f"Победа {args.home} {p['H']:.1%} | ничья {p['D']:.1%} | победа {args.away} {p['A']:.1%}.")
    if balanced:
        print(f"Равный матч по ожидаемым голам ({home_rate:.2f} — {away_rate:.2f}). "
              "Ничья возможна. В рекомендации сравниваю остальные рынки с доступными коэффициентами.")
    print(f"Недавние победы дома у {args.home} — {home_wins}, в гостях у {args.away} — {away_wins}.")

    print("\nТоталы")
    print(f"Ожидаемые голы {home_rate:.2f} — {away_rate:.2f}. "
          f"Общий ТБ 2,5 — {p['total_over_2.5']:.1%}, ТМ 2,5 — {p['total_under_2.5']:.1%}.")
    print(f"ТБ 3,5 — {p['total_over_3.5']:.1%}, ТМ 3,5 — {p['total_under_3.5']:.1%}.")
    print(f"ИТ меньше 1,5 у {args.home} — {p['home_under_1.5']:.1%}, "
          f"у {args.away} — {p['away_under_1.5']:.1%}. "
          f"ТБ 2,5 на недавней выборке — {frequency(sum(m.hg + m.ag >= 3 for m in sample), sample)}.")

    print("\nФора (0)")
    print(f"Выигрыш у {args.home} — {p['H']:.1%}, у {args.away} — {p['A']:.1%}. "
          f"Вероятность возврата при ничьей — {p['D']:.1%}.")

    print("\nОбе забьют")
    print(f"Да {p['btts_yes']:.1%} | нет {p['btts_no']:.1%}. "
          f"На недавней выборке обе забили в {frequency(sum(m.hg > 0 and m.ag > 0 for m in sample), sample)}.")

    for title, market, field, goals, line in (
        ("Первый тайм", "half1", "first_half_goals", 1, "ТБ 0,5"),
        ("Второй тайм", "half2", "second_half_goals", 1, "ТБ 0,5"),
        ("Жёлтые карточки", "yellow", "yellow_cards", 3, "ТБ 2,5"),
        ("Угловые", "corners", "corners", 8, "ТБ 7,5"),
    ):
        get_value = second_half_goals if field == "second_half_goals" else lambda match: getattr(match, field)
        values = [value for match in sample if (value := get_value(match)) is not None]
        print(f"\n{title}")
        if market in extra:
            chance = sum(weight for value, weight in extra[market] if value >= goals)
            print(f"{line} · вероятность модели {chance:.1%}.")
        if values:
            print(f"{line} — {sum(value >= goals for value in values)} из {len(values)} матчей "
                  f"с данными. Средний тотал {fmean(values):.1f}.")
        else:
            print("В архиве нет данных по этому рынку.")


def forecast(args, matches, refreshed=None):
    brief = brief_recommendation(args)
    rows, history = observations(matches, before=args.date)
    if not rows:
        raise ValueError("Нет матчей до указанной даты")
    teams = set(history.results)
    for team in (args.home, args.away):
        if team not in teams:
            raise ValueError(f"Не найдено название {team!r}. Команды в архиве: {', '.join(sorted(teams))}")
    if args.model:
        model = json.loads(args.model.read_text(encoding="utf-8"))
        if model.get("league", "epl") != args.league:
            raise ValueError("Указанная модель обучена для другого турнира.")
        if model.get("features") not in (list(FEATURES), list(FEATURES + match_context.FEATURES)):
            raise ValueError("Версия признаков файла модели не подходит")
        if date.fromisoformat(model["last_training_date"]) >= args.date:
            raise ValueError("Дата прогноза должна быть позже последнего матча обучения")
    else:
        through = args.train_through if args.train_through is not None else rows[-1][0].season
        model = fit(season_training(rows, through))
    matching = next((m for m in matches if m.day == args.date and
                     m.home == args.home and m.away == args.away), None)
    season = matching.season if matching else args.date.year - (args.date.month < 8)
    history.begin_season(season)
    same_day = [m for m in matches if m.day == args.date and available_before(args, m)]
    for match in same_day:
        history.update(match)
    h, a = history.pair(args.date, args.home, args.away)
    team_news = []
    if model["features"] == list(FEATURES + match_context.FEATURES):
        if not args.context_archive:
            raise ValueError("Для этой модели нужен --context-archive.")
        archive, live_snapshot = refreshed if refreshed is not None else ({}, {})
        context = match_context.Context(match_context.read_archive(args.context_archive) | archive)
        for match, _, _ in rows:
            context.update(match)
        for match in same_day:
            context.update(match)
        snapshot = live_snapshot
        if args.snapshot:
            if not args.kickoff or args.kickoff.tzinfo is None:
                raise ValueError("Для снимка укажите --kickoff с часовым поясом.")
            if args.kickoff.astimezone(match_context.LONDON).date() != args.date:
                raise ValueError("Дата матча и время начала не совпадают.")
            snapshot = match_context.pre_match(args.snapshot, args.kickoff)
        squads = snapshot.get("lineups", {})
        if squads and (set(squads) != {args.home, args.away} or
                       any(len(ids) != 11 or len(set(ids)) != 11 for ids in squads.values())):
            raise ValueError("В снимке нужны 11 разных идентификаторов FPL для каждой команды матча.")
        unavailable = defaultdict(set)
        for player in snapshot.get("players", []):
            if player["team"] in {args.home, args.away}:
                if not brief:
                    print(f"{player['team']} | {player['name']} | {player['news'] or player['status']}")
                availability = match_context.player_availability(player)
                if availability and availability != "под вопросом":
                    unavailable[player["team"]].add(player["id"])
                if availability:
                    note = player.get("news", "").strip()
                    team_news.append(f"{player['team']} · {player['name']} — {availability}"
                                     + (f". {note}" if note else ""))
        if not brief:
            for team in (args.home, args.away):
                last = context.last_seen.get((season, team))
                if last is None or (args.date - last).days > 14:
                    print(f"{team} | последняя игра в архиве FPL: {last or 'нет данных'}")
        extra_home, extra_away = context.features(season, args.home, args.away, squads, unavailable)
        h, a = h + extra_home, a + extra_away
        if not brief:
            print("Контекст состава: " + ("стартовые составы из снимка" if squads
                                          else "прогноз состава по недавним стартам"))
    elif args.snapshot or refreshed is not None:
        raise ValueError("Для снимка нужна расширенная модель.")
    hg, hm = goal_rate(model, h)
    ag, am = goal_rate(model, a)
    domestic_note = None
    if args.league in UEFA_CLUB_LEAGUES and not args.model:
        (hg, ag), domestic_note = uefa_domestic_form.adjust(args, rows, h, a, (hg, ag))
    p = prematch_probabilities(args.league, hg, ag)
    outcomes = None
    if args.league in UEFA_CLUB_LEAGUES and not args.model and getattr(args, "refresh", False):
        from sports_analysis.football import ucl_league_rating
        outcomes = ucl_league_rating.forecast(args.data.parent, args.date, args.home, args.away, rows, h, a, league=args.league)
        if outcomes:
            ucl_league_rating.apply_outcomes(p, outcomes)
    print(f"{args.date.isoformat()} | {args.home} — {args.away}")
    if args.report:
        extra = additional_distributions(args, matches)
        match_report(args, matches, p, hg, ag, extra)
        if args.league in UEFA_CLUB_LEAGUES:
            print("\nФорма в национальных лигах")
            print(domestic_note or "Недостаточно свежих данных по обеим командам для поправки.")
            print("Новости и предполагаемые составы не включены в численный прогноз.")
        if args.forecast_json:
            print("FORECAST_JSON " + json.dumps({
                "rates": (hg, ag), "extra": extra, "ucl_outcomes": outcomes,
            }), file=sys.stderr)
        if team_news:
            print("\nНовости состава (FPL)")
            for note in team_news:
                print(note)
        return
    if args.select:
        rule = model.get("selection")
        if not rule or args.date <= date.fromisoformat(rule["tuned_through"]):
            raise ValueError("Для --select нужна модель selection-backtest и дата после настройки.")
        confidence, pick = selection.winner(p, h[1], rule["weights"], rule["fraction"])
        print(f"1X2: {LABELS[pick]} ({confidence:.1%})" if confidence >= rule["threshold"] else "1X2: пропуск")
    if args.show_odds or brief:
        quotes = list(market_quotes(args, p))
        p, settlement = quoted_probabilities(
            p, quotes, hg, ag, additional_distributions(args, matches), league=args.league)
        if not args.show_odds:
            recommend_market(args, p, quotes, settlement)
            return
        show_market_odds(p, quotes)
        if args.recommend_total:
            recommend_market(args, p, quotes, settlement)
        return
    if args.select or (args.recommend_total and not args.odds and not args.bookmakers and not args.bookmaker):
        key = selection.best_total(p)
        print(f"{market_label(key)} | вероятность {p[key]:.1%}")
        return
    print(f"Ожидаемые голы: {hg:.2f} — {ag:.2f}. Обучение: {model['training_matches']} матчей.")
    for key, probability in p.items():
        print(f"{market_label(key):28} {probability:6.1%}  безубыточный коэффициент {1 / probability:.2f}")
    feature_labels = model["features"]
    if args.league != "epl":
        feature_labels = [name.replace("игр АПЛ", "игр турнира") for name in feature_labels]
    for team, values, effects in ((args.home, h, hm), (args.away, a, am)):
        season_results = [r for r in history.results[team] if r.season == season]
        if season_results:
            count = len(season_results)
            print(f"{team}, сезон до матча: {count} игр"
                  f"{' АПЛ' if args.league == 'epl' else ''}, "
                  f"{fmean(r.gf for r in season_results):.2f} забито и "
                  f"{fmean(r.ga for r in season_results):.2f} пропущено за игру.")
        else:
            print(f"{team}: в текущем сезоне ещё нет сыгранных матчей в архиве.")
        ranked = sorted(zip(feature_labels, values, effects), key=lambda x: abs(x[2]), reverse=True)
        print(f"Факторы {team} относительно средних значений обучения:")
        for label, value, effect in ranked[:3]:
            print(f"  {label}: {value:.2f} | вклад в ожидаемые голы {math.expm1(effect):+.1%}")
    print("Влияние признаков на основные линии (изменение против среднего признака):")
    alternatives = []
    for name, effects, is_home in ((args.home, hm, True), (args.away, am, False)):
        for label, effect in zip(feature_labels, effects):
            rate = (hg if is_home else ag) * math.exp(-effect)
            counter = probabilities(rate, ag) if is_home else probabilities(hg, rate)
            alternatives.append((name, label, counter))
    for key in (max(LABELS, key=p.get), "total_over_2.5", "home_over_1.5", "away_over_1.5"):
        changes = [(p[key] - alt[key], name, label) for name, label, alt in alternatives]
        change, team, label = max(changes, key=lambda row: abs(row[0]))
        print(f"  {market_label(key)}: {label} ({team}) {change * 100:+.1f} п. п.")
    if args.odds:
        candidates = []
        quotes = list(manual_quotes(args.odds, p))
        quoted, settlement = quoted_probabilities(
            p, quotes, hg, ag, additional_distributions(args, matches), league=args.league)
        for key, quote, _, _ in quotes:
            win_weight, loss_weight = settlement.get(key, (quoted[key], 1 - quoted[key]))
            edge = win_weight * (quote - 1) - loss_weight
            if quoted[key] >= MIN_RECOMMENDED_PROBABILITY and edge >= args.min_ev:
                candidates.append((edge, key, quote))
        if candidates:
            print("Кандидаты для виртуального теста:")
            for edge, key, quote in sorted(candidates, reverse=True):
                print(f"  {market_label(key)} | {quote:.2f} | оценка EV {edge:+.1%}")
        else:
            print("Пропустить: ни один вариант не прошёл пороги вероятности и EV.")
    else:
        print("Сигнал по ставкам отсутствует: для сравнения нужны актуальные коэффициенты.")


def live_result(event, local, names):
    comp = event["competitions"][0]
    # Счёт после дополнительного времени и буллитов не годится для рынков на 90 минут.
    if comp["status"]["type"]["name"] != "STATUS_FULL_TIME":
        return None
    start = datetime.fromisoformat(event["date"].replace("Z", "+00:00")).astimezone(local)
    sides = {side["homeAway"]: side for side in comp["competitors"]}
    home, away = sides["home"], sides["away"]
    home_name, away_name = [names.get(club_key(side["team"]["displayName"])) for side in (home, away)]
    if not home_name or not away_name:
        return None
    hg, ag = int(home["score"]), int(away["score"])
    stats = [{value["name"]: value.get("displayValue", "") for value in side.get("statistics", [])}
             for side in (home, away)]

    def count(side, key):
        value = stats[side].get(key)
        return int(value) if value and str(value).isdigit() else None

    corners = count(0, "wonCorners"), count(1, "wonCorners")
    corner_counts = corners if None not in corners else None
    details = comp.get("details", [])
    goals = [entry for entry in details if entry.get("scoringPlay") and not entry.get("shootout")]
    minutes = [re.match(r"(\d+)", entry.get("clock", {}).get("displayValue", "")) for entry in goals]
    first = (sum(int(minute[1]) <= 45 for minute in minutes)
             if len(goals) == hg + ag and all(minutes) and all(stats) else None)
    yellow = (sum(bool(entry.get("yellowCard")) for entry in details)
              if comp.get("playByPlayAvailable") and all(stats) else None)
    return Match(start.date(), start.year - (start.month < 8), home_name, away_name, hg, ag,
                 count(0, "shotsOnTarget"), count(1, "shotsOnTarget"), None, None, first,
                 sum(corner_counts) if corner_counts is not None else None, yellow, start, corner_counts)


def merge_recent_results(args, matches, competition):
    newest = {(m.day, m.home, m.away): m for m in matches}
    names = {club_key(team): team for match in matches for team in (match.home, match.away)}
    local = ZoneInfo(competition.timezone)

    def fetch_day(offset):
        day = args.date - timedelta(days=offset)
        try:
            payload = match_context.download(espn_scoreboard(args.league, day))
            return json.loads(payload)["events"]
        except (OSError, ValueError, KeyError):
            print(f"Не удалось обновить результаты ESPN за {day}.", file=sys.stderr)
            return []

    with ThreadPoolExecutor(max_workers=3) as pool:
        for events in pool.map(fetch_day, range(3)):
            for event in events:
                try:
                    current = live_result(event, local, names)
                except (KeyError, ValueError, TypeError, IndexError):
                    continue
                if current is None or current.live_kickoff >= min(args.kickoff, datetime.now(timezone.utc)):
                    continue
                key = current.day, current.home, current.away
                existing = newest.get(key)
                if existing is None:
                    newest[key] = current
                else:
                    fields = ("hs", "ass", "first_half_goals", "corners", "yellow_cards", "corner_counts")
                    missing = {field: getattr(current, field) for field in fields
                               if getattr(existing, field) is None}
                    newest[key] = replace(existing, live_kickoff=current.live_kickoff, **missing)
    return sorted(newest.values(), key=lambda m: (m.day, m.live_kickoff is not None, m.live_kickoff))


def available_before(args, match):
    return match.day < args.date or (
        match.day == args.date and match.live_kickoff is not None
        and getattr(args, "refresh", False) and match.live_kickoff < args.kickoff
    )


def refresh_for_match(args, matches):
    kickoff = args.kickoff
    if not kickoff or kickoff.tzinfo is None:
        raise ValueError("--refresh требует --kickoff с часовым поясом.")
    now = datetime.now(timezone.utc)
    if not now < kickoff <= now + timedelta(hours=48) or kickoff.astimezone(match_context.LONDON).date() != args.date:
        raise ValueError("--refresh предназначен для матчей в ближайшие 48 часов. Сверьте дату и время.")
    if not args.model or not args.context_archive or args.snapshot:
        raise ValueError("--refresh требует расширенную модель и --context-archive. Снимок загружается автоматически.")
    model = json.loads(args.model.read_text(encoding="utf-8"))
    if model.get("features") != list(FEATURES + match_context.FEATURES):
        raise ValueError("--refresh требует расширенную модель.")
    season = args.date.year - (args.date.month < 8)
    year_pair = f"{season % 100:02d}{(season + 1) % 100:02d}"
    results_url = f"https://www.football-data.co.uk/mmz4281/{year_pair}/E0.csv"
    fpl_url = ("https://raw.githubusercontent.com/vaastav/Fantasy-Premier-League/master/data/"
               f"{season}-{(season + 1) % 100:02d}/gws/merged_gw.csv")
    latest = parse_matches(match_context.download(results_url).decode("utf-8-sig").splitlines(), season)
    # Сохраняем уже известные игры, даже если источник временно отдаёт неполный сезон.
    merged = {(m.season, m.home, m.away): m for m in matches}
    merged.update({(m.season, m.home, m.away): m for m in latest})
    matches = merge_recent_results(args, sorted(merged.values(), key=lambda m: m.day), COMPETITIONS["epl"])
    if any(m.day == args.date and m.home == args.home and m.away == args.away for m in matches):
        raise ValueError("Этот матч уже есть в результатах как завершённый.")
    with TemporaryDirectory() as directory:
        source = Path(directory) / "fpl.csv"
        archive = Path(directory) / "fpl.json.gz"
        source.write_bytes(match_context.download(fpl_url))
        match_context.build_archive([source], matches, archive, verbose=not brief_recommendation(args))
        fpl = match_context.read_archive(archive)
    snapshot = match_context.validate_snapshot(match_context.current_status(), kickoff)
    if not brief_recommendation(args):
        print(f"Обновление получено {snapshot['observed_at']}. "
              f"Последний результат в источнике {max(m.day for m in latest)}, "
              f"последняя игра во вновь загруженном FPL {max(key[0] for key in fpl)}.")
    return matches, (fpl, snapshot)


def refresh_competition(args, matches, competition):
    kickoff = args.kickoff
    now = datetime.now(timezone.utc)
    if not kickoff or kickoff.tzinfo is None or not now < kickoff <= now + timedelta(hours=48):
        raise ValueError("--refresh требует --kickoff с часовым поясом для матча в ближайшие 48 часов.")
    if kickoff.astimezone(ZoneInfo(competition.timezone)).date() != args.date:
        raise ValueError("Дата матча и время начала не совпадают.")
    season_start = 7 if competition.division == "RUS" else 8
    season = args.date.year - (args.date.month < season_start)
    merged = {(m.day, m.home, m.away): m for m in matches}
    try:
        latest = download_results(competition, season)
        rows = parse_matches(latest.decode("utf-8-sig").splitlines(), season, competition.division)
    except (OSError, ValueError):
        if not competition.uefa:
            raise
        args.uefa_archive_fallback = True
    else:
        merged.update({(m.day, m.home, m.away): m for m in rows})
    matches = merge_recent_results(args, sorted(merged.values(), key=lambda m: m.day), competition)
    if any(m.day == args.date and m.home == args.home and m.away == args.away for m in matches):
        raise ValueError("Этот матч уже есть в результатах как завершённый.")
    return matches


def spaced_sample(rows, season):
    # Один матч из каждой пятёрки, выбранный только по порядку игр и году.
    random = Random(season)
    positions = []
    for start in range(0, len(rows), 5):
        first = max(start, positions[-1] + 2) if positions else start
        stop = min(start + 5, len(rows))
        if first < stop:
            positions.append(random.randrange(first, stop))
    return [rows[position] for position in positions]


def seasonal_backtest(args, matches):
    rows, _ = observations(matches)
    archive = match_context.read_archive(args.archive)
    enriched = match_context.rows_with_context(rows, match_context.Context(archive))
    projected = match_context.rows_with_context(rows, match_context.Context(archive), projected=True)
    context_rows = {row[0]: row for row in projected}
    totals = defaultdict(lambda: [0, 0, 0])
    selected_totals = [0, 0, 0]

    def report(label, model, games):
        hits = total_hits = 0
        for match, home, away in games:
            p = probabilities(goal_rate(model, home)[0], goal_rate(model, away)[0])
            hits += max(LABELS, key=p.get) == selection.result(match)
            total_hits += selection.total_hit(selection.best_total(p), match)
        denominator = len(games)
        print(f"{label} | 1X2 {hits}/{denominator} ({hits / denominator:.1%}) "
              f"| тотал {total_hits}/{denominator} ({total_hits / denominator:.1%})")
        aggregate = totals[label]
        for index, value in enumerate((hits, total_hits, denominator)):
            aggregate[index] += value

    def report_selection(training, validation, games):
        # Одна модель для калибровки и проверки, обученная до обоих сезонов.
        model = fit(training, FEATURES + match_context.FEATURES)
        weights = selection.fit_elo(training)

        def forecasts(part, fraction):
            results = []
            for match, home, away in part:
                p = probabilities(goal_rate(model, home)[0], goal_rate(model, away)[0])
                confidence, pick = selection.winner(p, home[1], weights, fraction)
                results.append((confidence, pick == selection.result(match)))
            return results

        candidates = []
        for fraction in (0., 0.5, 1.):
            scores = forecasts(validation, fraction)
            ordered = sorted((confidence for confidence, _ in scores), reverse=True)
            threshold = ordered[math.ceil(0.2 * len(ordered)) - 1]
            selected = [hit for confidence, hit in scores if confidence >= threshold]
            candidates.append((sum(selected) / len(selected), fraction, threshold))
        _, fraction, threshold = max(candidates, key=lambda item: item[0])
        selected = [hit for confidence, hit in forecasts(games, fraction) if confidence >= threshold]
        print(f"1X2 с отбором | попадания {sum(selected)}/{len(selected)} "
              f"| охват {len(selected)}/{len(games)} | вес Elo {fraction:.0%}")
        selected_totals[0] += sum(selected)
        selected_totals[1] += len(selected)
        selected_totals[2] += len(games)

    for season in sorted({m.season for m, _, _ in rows}):
        previous = [row for row in rows if row[0].season < season]
        season_rows = [row for row in rows if row[0].season == season]
        print(f"Сезон {season}/{(season + 1) % 100:02d}")
        if len(previous) < 100:
            print("Нужна история хотя бы 100 матчей до начала сезона.")
            continue
        report("Базовая", fit(previous), spaced_sample(season_rows, season))
        training = [row for row in enriched if row[0].season < season]
        eligible = [row for row in season_rows if row[0] in context_rows]
        if len(training) < 100 or not eligible:
            print("Для расширенной модели пока нет достаточной истории или покрытия.")
            continue
        games = spaced_sample(eligible, season)
        common_training = [(m, h[:len(FEATURES)], a[:len(FEATURES)]) for m, h, a in training]
        report("Базовая на тех же матчах", fit(common_training), games)
        contextual_games = [context_rows[row[0]] for row in games]
        report("Расширенная", fit(training, FEATURES + match_context.FEATURES), contextual_games)
        calibration_training = [row for row in training if row[0].season < season - 1]
        validation = [row for row in projected if row[0].season == season - 1]
        if len(calibration_training) >= 100 and validation:
            report_selection(calibration_training, validation, contextual_games)
    print("Всего по сезонным выборкам")
    for label, (hits, total_hits, denominator) in totals.items():
        print(f"{label} | 1X2 {hits}/{denominator} ({hits / denominator:.1%}) "
              f"| тотал {total_hits}/{denominator} ({total_hits / denominator:.1%})")


    hits, selected, available = selected_totals
    if available:
        accuracy = f"{hits / selected:.1%}" if selected else "нет прогнозов"
        print(f"Всего 1X2 с отбором | {hits}/{selected} ({accuracy}) "
              f"| охват {selected}/{available} ({selected / available:.1%})")


def context_backtest(args, matches):
    rows, _ = observations(matches)
    archive = match_context.read_archive(args.archive)
    enriched = match_context.rows_with_context(rows, match_context.Context(archive))
    training = [row for row in enriched if row[0].season <= args.train_through]
    testing = [row for row in enriched if row[0].season > args.train_through]
    if not testing:
        raise ValueError("В архиве нет матчей после периода обучения.")
    baseline_training = [(m, h[:len(FEATURES)], a[:len(FEATURES)]) for m, h, a in training]
    models = (("Базовая", fit(baseline_training)),
              ("С контекстом", fit(training, FEATURES + match_context.FEATURES)))
    print(f"Обучение на одинаковых матчах: {len(training)}")
    projected = [row for row in match_context.rows_with_context(
        rows, match_context.Context(archive), projected=True
    ) if row[0].season > args.train_through]
    for phase, test_rows in (("Архивные составы", testing), ("Прогноз составов", projected)):
        for season in sorted({m.season for m, _, _ in test_rows}):
            games = [row for row in test_rows if row[0].season == season]
            print(f"{phase}, сезон {season}/{(season + 1) % 100:02d}, матчей: {len(games)}")
            for label, model in models:
                hits, total_hits = 0, 0
                for match, h, a in games:
                    p = probabilities(goal_rate(model, h)[0], goal_rate(model, a)[0])
                    hits += max(LABELS, key=p.get) == selection.result(match)
                    total_hits += selection.total_hit(selection.best_total(p), match)
                metrics = evaluate(games, training, model)
                print(f"{label}: 1X2 {hits}/{len(games)}, тотал {total_hits}/{len(games)}, "
                      f"log loss 1X2 {metrics['1X2 модель']['log_loss']:.5f}, "
                      f"log loss ТБ/ТМ 2.5 {metrics['Тотал 2.5 модель']['log_loss']:.5f}")
    validation = [row for row in projected if row[0].season == args.train_through + 1]
    holdout = [row for row in projected if row[0].season > args.train_through + 1]
    model = models[1][1]
    if validation and holdout:
        def score(home, away):
            return probabilities(goal_rate(model, home)[0], goal_rate(model, away)[0])

        print("Отбор 1X2 с прогнозируемыми составами")
        selection.experiment(training, validation, holdout, model, score)
    if args.model_out:
        args.model_out.write_text(json.dumps(model, ensure_ascii=False, indent=2) + "\n",
                                  encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--league", choices=COMPETITIONS, default="epl", help="турнир")
    parser.add_argument("--data", type=Path, help="каталог CSV")
    sub = parser.add_subparsers(dest="action", required=True)
    download = sub.add_parser("fetch", help="скачать сезоны")
    download.add_argument("first", type=int)
    download.add_argument("last", type=int)
    check = sub.add_parser("backtest", help="проверить на более поздних сезонах")
    check.add_argument("--train-through", type=int, default=2024)
    check.add_argument("--out", type=Path)
    check.add_argument("--model-out", type=Path)
    select_test = sub.add_parser("selection-backtest", help="настроить отбор и проверить на следующем сезоне")
    select_test.add_argument("--train-through", type=int, default=2024)
    select_test.add_argument("--model-out", type=Path)
    context_import = sub.add_parser("import-fpl", help="сопоставить архивы FPL с матчами")
    context_import.add_argument("--out", required=True, type=Path)
    context_import.add_argument("csv", nargs="+", type=Path)
    context_check = sub.add_parser("context-backtest", help="проверить модель с данными FPL")
    context_check.add_argument("--archive", required=True, type=Path)
    context_check.add_argument("--train-through", type=int, default=2024)
    context_check.add_argument("--model-out", type=Path)
    seasonal = sub.add_parser("seasonal-backtest", help="проверить разнесённые матчи каждого сезона")
    seasonal.add_argument("--archive", type=Path, default=Path("data/fpl-context.json.gz"))
    snapshot = sub.add_parser("capture-fpl", help="сохранить текущие статусы игроков FPL")
    snapshot.add_argument("--out", required=True, type=Path)
    predict = sub.add_parser("predict", help="получить прогноз на пару команд")
    predict.add_argument("date", type=date.fromisoformat)
    predict.add_argument("home")
    predict.add_argument("away")
    model_source = predict.add_mutually_exclusive_group()
    model_source.add_argument("--train-through", type=int)
    model_source.add_argument("--model", type=Path)
    odds_source = predict.add_mutually_exclusive_group()
    odds_source.add_argument("--odds", metavar="РЫНОК=КОЭФФИЦИЕНТ", nargs="+")
    odds_source.add_argument("--bookmakers", metavar="РЕГИОНЫ", nargs="?", const="uk",
                             help="загрузить коэффициенты и рекомендовать один рынок; по умолчанию uk")
    odds_source.add_argument("--bookmaker", metavar="КОД",
                             help="загрузить линии конкретного букмекера из The Odds API")
    predict.add_argument("--report", action="store_true", help="разбор матча по рынкам и недавней статистике")
    predict.add_argument("--pick-json", action="store_true", help=argparse.SUPPRESS)
    predict.add_argument("--candidates-json", action="store_true", help=argparse.SUPPRESS)
    predict.add_argument("--forecast-json", action="store_true", help=argparse.SUPPRESS)
    predict.add_argument("--event-id", help=argparse.SUPPRESS)
    predict.add_argument("--show-odds", action="store_true",
                         help="показать котировки на общие и индивидуальные тоталы и «Обе забьют»")
    predict.add_argument("--recommend-total", action="store_true",
                         help="выбрать тотал по вероятности или один рынок по переданным коэффициентам")
    predict.add_argument("--select", action="store_true", help="отобранный исход и один тотал без коэффициентов")
    predict.add_argument("--refresh", action="store_true", help="обновить результаты, FPL и статусы перед прогнозом")
    predict.add_argument("--context-archive", type=Path)
    predict.add_argument("--snapshot", type=Path)
    predict.add_argument("--kickoff", type=datetime.fromisoformat)
    predict.add_argument("--min-ev", type=float, default=DEFAULT_MIN_EV)
    args = parser.parse_args()
    competition = COMPETITIONS[args.league]
    if args.data is None:
        args.data = Path("data") if args.league == "epl" else Path("data") / args.league
    try:
        if args.league != "epl" and args.action in {"capture-fpl", "import-fpl", "context-backtest", "seasonal-backtest"}:
            raise ValueError("Эта команда доступна для АПЛ.")
        if args.action == "fetch":
            fetch(args.data, args.first, args.last, competition)
            return
        if args.action == "capture-fpl":
            match_context.capture(args.out)
            return
        matches = load(args.data, competition.division)
        if args.action == "import-fpl":
            match_context.build_archive(args.csv, matches, args.out)
            return
        if args.action == "seasonal-backtest":
            seasonal_backtest(args, matches)
            return
        if args.action == "context-backtest":
            context_backtest(args, matches)
            return
        if args.action == "selection-backtest":
            rows, _ = observations(matches)
            training = season_training(rows, args.train_through)
            model = fit(training)
            validation = [row for row in rows if row[0].season == args.train_through + 1]
            test = [row for row in rows if row[0].season > args.train_through + 1]
            def score(home, away):
                return probabilities(goal_rate(model, home)[0], goal_rate(model, away)[0])
            selection.experiment(training, validation, test, model, score)
            model["league"] = args.league
            if args.model_out:
                args.model_out.write_text(json.dumps(model, ensure_ascii=False, indent=2), encoding="utf-8")
            return
        if args.action == "predict":
            if args.report and (args.select or args.show_odds):
                raise ValueError("--report используйте отдельно от --select и --show-odds.")
            if args.league != "epl":
                def team_lookup(name):
                    return club_key(name) if args.league in {"rpl", "uecl"} else name_key(team_name(name))

                names = {team_lookup(t): t for m in matches
                         if m.day < args.date for t in (m.home, m.away)}
                args.home, args.away = (names.get(team_lookup(t), team_name(t))
                                       for t in (args.home, args.away))
                default_model = args.data / "model.json"
                if args.league not in UEFA_CLUB_LEAGUES and not args.model and args.train_through is None and default_model.is_file():
                    args.model = default_model
            if args.select and (not args.model or args.odds or args.bookmakers or args.bookmaker or args.show_odds):
                raise ValueError("--select требует --model и работает без коэффициентов")
            if args.home == args.away or not math.isfinite(args.min_ev) or args.min_ev < 0:
                raise ValueError("Нужны разные команды и конечный неотрицательный порог EV")
            refreshed = None
            if args.refresh and args.league == "epl":
                matches, refreshed = refresh_for_match(args, matches)
            elif args.refresh:
                matches = refresh_competition(args, matches, competition)
            forecast(args, matches, refreshed)
            return
        rows, _ = observations(matches)
        training = season_training(rows, args.train_through)
        model = fit(training)
        model["league"] = args.league
        holdout = [row for row in rows if row[0].season > args.train_through]
        if not holdout:
            raise ValueError("После периода обучения нет матчей для проверки")
        report = {
            "training_matches": len(training),
            "training_seasons": sorted({m.season for m, *_ in training}),
            "test": {
                str(year): {
                    "first_date": games[0][0].day.isoformat(),
                    "last_date": games[-1][0].day.isoformat(),
                    "matches": len(games),
                    "metrics": evaluate(games, training, model),
                }
                for year in sorted({m.season for m, *_ in holdout})
                if (games := [row for row in holdout if row[0].season == year])
            },
        }
        output = json.dumps(report, ensure_ascii=False, indent=2)
        if args.out:
            args.out.write_text(output + "\n", encoding="utf-8")
        if args.model_out:
            args.model_out.write_text(json.dumps(model, ensure_ascii=False, indent=2) + "\n",
                                      encoding="utf-8")
        print(output)
    except (OSError, ValueError, ArithmeticError) as exc:
        parser.exit(2, f"Ошибка: {exc}\n")


if __name__ == "__main__":
    main()
