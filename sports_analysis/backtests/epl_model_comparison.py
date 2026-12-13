"""Chronological comparison of EPL market blends and a bivariate score model."""
import json
from statistics import fmean

from sports_analysis.football import epl
from sports_analysis.football import match_context
from sports_analysis.common import selection
from sports_analysis.backtests.epl_outcome_backtest import ROOT, OUTCOMES, replay, week_interval

GRID = tuple(i / 20 for i in range(21))
TOTAL = ("total_over_2.5", "total_under_2.5")
BTTS = ("btts_yes", "btts_no")


def bivariate(home, away, fraction):
    shared = min(home, away) * fraction
    hp, ap = epl.distribution(home - shared), epl.distribution(away - shared)
    cp = epl.distribution(shared)
    p = dict.fromkeys((*OUTCOMES, *TOTAL, *BTTS), 0.0)
    for i, h in enumerate(hp):
        for j, a in enumerate(ap):
            mass = h * a
            p["H" if i > j else "A" if j > i else "D"] += mass
            p[TOTAL[1]] += mass * sum(cp[:max(0, (2 - i - j) // 2 + 1)])
            if not (i and j):
                p[BTTS[1]] += mass * cp[0]
    p[TOTAL[0]] = 1 - p[TOTAL[1]]
    p[BTTS[0]] = 1 - p[BTTS[1]]
    return p


def score_probability(hg, ag, home, away, fraction):
    shared = min(home, away) * fraction
    hp, ap, cp = (epl.distribution(rate) for rate in (home - shared, away - shared, shared))
    return sum(hp[hg - k] * ap[ag - k] * cp[k] for k in range(min(hg, ag) + 1))


def evaluate(name, rows, forecasts):
    losses, brier, ranked = [], [], []
    for (match, actual, _), p in zip(rows, forecasts):
        losses.append(epl.logloss(p[actual]))
        brier.append(sum((v - (k == actual)) ** 2 for k, v in p.items()))
        chosen = max(p, key=p.get)
        ranked.append((p[chosen], chosen == actual))
    top = sorted(ranked, key=lambda x: x[0], reverse=True)[:30]
    print(f"{name:26} | {sum(y for _, y in ranked):3}/{len(rows)} | "
          f"log loss {fmean(losses):.5f} | Brier {fmean(brier):.5f} | "
          f"топ-30 {sum(y for _, y in top)}/{len(top)}")
    return losses


def blend(model, market, weight):
    return {k: (1 - weight) * model[k] + weight * market[k] for k in model}


def main():
    model = json.loads((ROOT / "context-model.json").read_text())
    context = match_context.read_archive(ROOT / "data/fpl-context.json.gz")
    games = list(replay(epl.load(ROOT / "data"), model, context))
    training = [r for r in games if r[0].season == 2025]
    test = [r for r in games if r[0].season == 2026]
    shared = min(GRID[:-1], key=lambda f: fmean(
        epl.logloss(score_probability(m.hg, m.ag, h, a, f)) for m, h, a in training))
    print(f"Настройка {len(training)} матчей; тест {len(test)}; доля общей компоненты {shared:.0%}")
    for label, keys, result, odds in (
        ("1X2", OUTCOMES, selection.result, lambda m: m.odds_1x2),
        ("Тотал 2,5", TOTAL, lambda m: TOTAL[int(m.hg + m.ag < 3)], lambda m: m.odds_total),
        ("Обе забьют", BTTS, lambda m: BTTS[int(not (m.hg and m.ag))], None),
    ):
        def prepare(rows):
            return [(m, result(m), (h, a)) for m, h, a in rows if odds is None or odds(m)]
        def forecast(rows, predictor):
            return [{k: predictor(*rates)[k] for k in keys} for _, _, rates in rows]
        def market(rows):
            return [dict(zip(keys, epl.no_vig(odds(m)))) for m, _, _ in rows]
        rows = prepare(test)
        base = forecast(rows, epl.probabilities)
        forecasts = {"Текущая": base, "Двумерный Пуассон":
                     forecast(rows, lambda h, a: bivariate(h, a, shared))}
        print(f"\n{label} · {len(rows)} матчей")
        if odds is not None:
            earlier = prepare(training)
            earlier_model, earlier_market = forecast(earlier, epl.probabilities), market(earlier)
            weight = min(GRID, key=lambda w: fmean(
                epl.logloss(blend(p, q, w)[y])
                for (_, y, _), p, q in zip(earlier, earlier_model, earlier_market)))
            quotes = market(rows)
            print(f"Вес рынка подобран на {len(earlier)} матчах: {weight:.0%}")
            forecasts["Рынок без маржи"] = quotes
            forecasts["Смесь 50/50"] = [blend(p, q, .5) for p, q in zip(base, quotes)]
            forecasts["Смесь с подбором веса"] = [blend(p, q, weight) for p, q in zip(base, quotes)]
        losses = {name: evaluate(name, rows, values) for name, values in forecasts.items()}
        for name, values in list(losses.items())[1:]:
            week_interval(rows, losses["Текущая"], values, name)


if __name__ == "__main__":
    main()
