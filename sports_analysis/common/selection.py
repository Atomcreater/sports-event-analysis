"""Выбор исхода и тотала по предматчевым вероятностям."""
import math


OUTCOMES = ("H", "D", "A")


def result(match):
    return "H" if match.hg > match.ag else "A" if match.hg < match.ag else "D"


def elo_probs(weights, difference):
    scores = [bias + slope * difference for bias, slope in weights]
    peak = max(scores)
    mass = [math.exp(score - peak) for score in scores]
    total = sum(mass)
    return [value / total for value in mass]


def fit_elo(rows):
    # Три класса с отдельными свободными членами для домашних матчей.
    weights = [[0., 0.] for _ in OUTCOMES]
    samples = [(home[1], OUTCOMES.index(result(match))) for match, home, _ in rows]
    for _ in range(150):
        grad = [[0., 0.] for _ in OUTCOMES]
        for diff, actual in samples:
            for i, probability in enumerate(elo_probs(weights, diff)):
                error = probability - (i == actual)
                grad[i][0] += error
                grad[i][1] += error * diff
        for pair, gradient in zip(weights, grad):
            for i in (0, 1):
                pair[i] -= 0.3 * gradient[i] / len(samples)
    return weights


def winner(p, difference, weights, fraction):
    direct = elo_probs(weights, difference)
    scores = [(1 - fraction) * p[key] + fraction * value for key, value in zip(OUTCOMES, direct)]
    index = max(range(3), key=scores.__getitem__)
    return scores[index], OUTCOMES[index]


TOTAL_PREFIXES = ("total_", "home_", "away_")


def best_total(p):
    return max((key for key in p if key.startswith(TOTAL_PREFIXES)), key=p.get)


def total_hit(key, match):
    side, direction, line = key.split("_")
    goals = {"home": match.hg, "away": match.ag, "total": match.hg + match.ag}[side]
    return (goals > float(line)) == (direction == "over")


def experiment(training, validation_rows, test_rows, model, predict_score):
    weights = fit_elo(training)
    def prepare(part):
        return [(match, home[1], predict_score(home, away))
                for match, home, away in part]
    validation = prepare(validation_rows)
    test = prepare(test_rows)
    if not validation or not test:
        raise ValueError("После обучения нужны отдельные сезоны для настройки и проверки.")
    def forecasts(part, fraction):
        records = []
        for match, diff, p in part:
            confidence, pick = winner(p, diff, weights, fraction)
            records.append((confidence, pick == result(match)))
        return records
    candidates = []
    for fraction in (0., 0.5, 1.):
        records = forecasts(validation, fraction)
        ordered = sorted((p for p, _ in records), reverse=True)
        threshold = ordered[math.ceil(0.2 * len(records)) - 1]
        selected = [hit for p, hit in records if p >= threshold]
        candidates.append((sum(selected) / len(selected), fraction, threshold))
    baseline_threshold = candidates[0][2]
    _, fraction, threshold = max(candidates, key=lambda item: item[0])
    model["selection"] = dict(weights=weights, fraction=fraction, threshold=threshold,
                              tuned_through=str(validation[-1][0].day))
    print(f"Вес модели Elo {fraction:.0%}, порог {threshold:.4%}")
    fixed = max((key for key in validation[0][2] if key.startswith(TOTAL_PREFIXES)),
                key=lambda key: sum(total_hit(key, match) for match, _, _ in training))
    for label, part in (("Настройка", validation), ("Проверка", test)):
        records = forecasts(part, fraction)
        selected = [hit for p, hit in records if p >= threshold]
        print(f"{label}: 1X2 {sum(selected)}/{len(selected)}, охват {len(selected)}/{len(part)}, "
              f"все исходы {sum(hit for _, hit in records)}/{len(part)}")
        baseline = [hit for p, hit in forecasts(part, 0.) if p >= baseline_threshold]
        print(f"Исходная модель с отбором: {sum(baseline)}/{len(baseline)}")
        print(f"Тоталы {sum(total_hit(best_total(p), m) for m, _, p in part)}/{len(part)}, "
              f"{fixed}: {sum(total_hit(fixed, m) for m, _, _ in part)}/{len(part)}")
    return model
