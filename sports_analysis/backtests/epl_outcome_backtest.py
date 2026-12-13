"""Chronological 1X2 comparison of the bot's EPL model and a low-score correction."""

import argparse
from collections import defaultdict
from datetime import date
from itertools import groupby
import json
import math
from pathlib import Path
from random import Random
import sqlite3
from statistics import fmean

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.football import epl
from sports_analysis.football import match_context
from sports_analysis.common import selection

ROOT = PROJECT_ROOT
OUTCOMES = tuple(epl.LABELS)


def replay(matches, model, archive):
    rows, _ = epl.observations(matches)
    context = match_context.Context(archive)
    cutoff = date.fromisoformat(model["last_training_date"])
    for day, group in groupby(rows, key=lambda row: row[0].day):
        games = list(group)
        if day > cutoff:
            for match, home, away in games:
                # Use projected lineups and only completed matches from prior dates.
                home_extra, away_extra = context.features(match.season, match.home, match.away, {}, {})
                home_rate, _ = epl.goal_rate(model, home + home_extra)
                away_rate, _ = epl.goal_rate(model, away + away_extra)
                yield match, home_rate, away_rate
        for match, _, _ in games:
            context.update(match)


def fit_rho(games):
    # Each observed low-score cell contributes log(1 + slope * rho).
    slopes = []
    lower, upper = -math.inf, math.inf
    for match, home, away in games:
        cells = {(0, 0): -home * away, (0, 1): home, (1, 0): away, (1, 1): -1}
        lower = max(lower, -1 / max(home, away))
        upper = min(upper, 1 / max(1, home * away))
        if (match.hg, match.ag) in cells:
            slopes.append(cells[match.hg, match.ag])
    if not slopes:
        raise ValueError("Для настройки поправки нужны матчи с низким счётом")
    for _ in range(60):
        rho = (lower + upper) / 2
        gradient = sum(slope / (1 + slope * rho) for slope in slopes)
        if gradient > 0:
            lower = rho
        else:
            upper = rho
        if upper - lower < 1e-12:
            break
    return (lower + upper) / 2


def corrected_outcomes(base, home, away, rho):
    if not -1 / max(home, away) <= rho <= 1 / max(1, home * away):
        raise ValueError("Поправка даёт отрицательную вероятность счёта")
    # 0:0 and 1:1 each lose delta, while 1:0 and 0:1 each gain it.
    delta = rho * home * away * math.exp(-home - away)
    return {"H": base["H"] + delta, "D": base["D"] - 2 * delta, "A": base["A"] + delta}


def metrics(label, games, forecasts):
    actual = [selection.result(match) for match, *_ in games]
    chosen = [max(p, key=p.get) for p in forecasts]
    hits = [pick == result for pick, result in zip(chosen, actual)]
    confidence = [p[pick] for p, pick in zip(forecasts, chosen)]
    loss = [epl.logloss(p[result]) for p, result in zip(forecasts, actual)]
    brier = fmean(sum((p[key] - (key == result)) ** 2 for key in OUTCOMES)
                  for p, result in zip(forecasts, actual))
    mean_draw = fmean(p["D"] for p in forecasts)
    draw_rate = actual.count("D") / len(actual)
    print(f"{label} | 1X2 {sum(hits)}/{len(hits)} ({fmean(hits):.1%}) | "
          f"log loss {fmean(loss):.5f} | Brier {brier:.5f} | "
          f"ничьи {mean_draw:.1%} / факт {draw_rate:.1%}")
    for threshold in (.55, .70):
        selected = [(prob, hit) for prob, hit in zip(confidence, hits) if prob >= threshold]
        if selected:
            expected, correct = zip(*selected)
            print(f"  ≥{threshold:.0%} | охват {len(selected)}/{len(games)} ({len(selected)/len(games):.1%}) | "
                  f"попадания {sum(correct)}/{len(correct)} ({fmean(correct):.1%}) | "
                  f"средний прогноз {fmean(expected):.1%}")
        else:
            print(f"  ≥{threshold:.0%} | охват 0/{len(games)}")
    return loss


def week_interval(games, baseline_loss, adjusted_loss, label):
    weeks = defaultdict(list)
    for (match, *_), baseline, adjusted in zip(games, baseline_loss, adjusted_loss):
        weeks[match.day.isocalendar()[:2]].append(adjusted - baseline)
    blocks = list(weeks.values())
    if len(blocks) < 2:
        return
    rng = Random(42)
    differences = sorted(
        fmean(value for week in rng.choices(blocks, k=len(blocks)) for value in week)
        for _ in range(3000)
    )
    print(f"Разница log loss ({label} минус текущая), 95% интервал по неделям | "
          f"{differences[75]:+.5f} … {differences[2924]:+.5f} | недель {len(blocks)}")


def compare_market(games, current, market):
    blend = [{key: (own[key] + book[key]) / 2 for key in OUTCOMES}
             for own, book in zip(current, market)]
    base_loss = metrics("Текущая", games, current)
    metrics("Рынок без маржи", games, market)
    blend_loss = metrics("Текущая + рынок 50/50", games, blend)
    week_interval(games, base_loss, blend_loss, "смесь")


def saved_market_test(path, matches):
    if not path.is_file():
        print("Журнал предматчевых снимков ещё не создан.")
        return
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        table = db.execute("SELECT 1 FROM sqlite_master WHERE name='epl_outcome_snapshots'").fetchone()
        snapshots = db.execute("SELECT payload FROM epl_outcome_snapshots ORDER BY captured_at").fetchall() if table else []
    results = {(m.day.isoformat(), m.home, m.away): m for m in matches}
    games, current, market = [], [], []
    for (payload,) in snapshots:
        snapshot = json.loads(payload)
        match = results.get((snapshot["day"], snapshot["home"], snapshot["away"]))
        if match:
            games.append((match,))
            current.append(snapshot["current"])
            market.append(dict(zip(OUTCOMES, epl.no_vig(snapshot["quotes"]))))
    print(f"Снимки ESPN до начала игры | завершено с результатом в архиве {len(games)}/{len(snapshots)}")
    if games:
        compare_market(games, current, market)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--holdout-season", type=int, help="Год начала тестового сезона")
    mode.add_argument("--saved-market", type=Path, help="База предматчевых снимков из кеша бота")
    parser.add_argument("--market-only", action="store_true", help="Сравнить рынок без настройки поправки")
    args = parser.parse_args()
    matches = epl.load(ROOT / "data")
    if args.saved_market:
        saved_market_test(args.saved_market, matches)
        return
    model = json.loads((ROOT / "context-model.json").read_text(encoding="utf-8"))
    archive = match_context.read_archive(ROOT / "data/fpl-context.json.gz")
    games = list(replay(matches, model, archive))
    tuning = [row for row in games if row[0].season < args.holdout_season]
    holdout = [row for row in games if row[0].season == args.holdout_season]
    if not holdout or (not args.market_only and not tuning):
        parser.error("Нужны матчи для настройки после обучения модели и отдельный тестовый сезон.")

    print(f"Тест | {holdout[0][0].day} … {holdout[-1][0].day} | {len(holdout)} матчей")
    baseline = []
    for _, home, away in holdout:
        probabilities = epl.probabilities(home, away)
        baseline.append({key: probabilities[key] for key in OUTCOMES})
    if not args.market_only:
        rho = fit_rho(tuning)
        print(f"Модель обучена по {model['last_training_date']} | настройка ρ {rho:+.5f} "
              f"на {len(tuning)} матчах ({tuning[0][0].day} … {tuning[-1][0].day})")
        adjusted = [corrected_outcomes(p, home, away, rho)
                    for (_, home, away), p in zip(holdout, baseline)]
        base_loss = metrics("Текущая", holdout, baseline)
        adjusted_loss = metrics("Диксон—Коулз", holdout, adjusted)
        week_interval(holdout, base_loss, adjusted_loss, "поправка")

    indices = [i for i, (match, *_) in enumerate(holdout) if match.odds_1x2]
    if indices:
        print(f"Сравнение с рынком | котировки AvgH/AvgD/AvgA есть у {len(indices)}/{len(holdout)}")
        quoted = [holdout[i] for i in indices]
        current = [baseline[i] for i in indices]
        market = [dict(zip(OUTCOMES, epl.no_vig(match.odds_1x2))) for match, *_ in quoted]
        compare_market(quoted, current, market)


if __name__ == "__main__":
    main()
