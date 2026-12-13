"""Replay a small online 1X2 calibrator without changing Telegram forecasts."""
from itertools import groupby
import json
import math
from statistics import fmean

from sports_analysis.football import epl
from sports_analysis.backtests.epl_outcome_backtest import OUTCOMES, ROOT, metrics, replay, week_interval
from sports_analysis.football import match_context
from sports_analysis.common import selection

LEARNING_RATE = 0.02
SHRINKAGE = 0.10


def calibrated(probabilities, offsets):
    weights = {key: probabilities[key] * math.exp(offsets[key]) for key in OUTCOMES}
    total = sum(weights.values())
    return {key: value / total for key, value in weights.items()}


def progressive(games):
    offsets = dict.fromkeys(OUTCOMES, 0.0)
    for _, group in groupby(games, key=lambda row: row[0].day):
        day = []
        for match, home, away in group:
            baseline = {key: value for key, value in epl.probabilities(home, away).items() if key in OUTCOMES}
            adjusted = calibrated(baseline, offsets)
            day.append((adjusted, selection.result(match)))
            yield match, baseline, adjusted
        # The archive has dates only. Update after every forecast for the date.
        for key in OUTCOMES:
            gradient = fmean((result == key) - p[key] for p, result in day)
            offsets[key] += LEARNING_RATE * (gradient - SHRINKAGE * offsets[key])


def main():
    model = json.loads((ROOT / "context-model.json").read_text(encoding="utf-8"))
    archive = match_context.read_archive(ROOT / "data/fpl-context.json.gz")
    games = replay(epl.load(ROOT / "data"), model, archive)
    for season, group in groupby(progressive(games), key=lambda row: row[0].season):
        matches, baseline, adjusted = zip(*group)
        rows = [(match,) for match in matches]
        print(f"Сезон {season}/{(season + 1) % 100:02d} | {matches[0].day} … {matches[-1].day}")
        base_loss = metrics("Текущая", rows, baseline)
        online_loss = metrics("Онлайн-калибровка", rows, adjusted)
        week_interval(rows, base_loss, online_loss, "онлайн-калибровка")


if __name__ == "__main__":
    main()
