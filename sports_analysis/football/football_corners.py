"""Prematch distribution of total corners in regulation time."""

from collections import Counter
import math
from statistics import fmean

MIN_MATCHES = 100
PRIOR_MATCHES = 16


def total_distribution(matches, home, away):
    """Fit from one league's completed matches, ordered by date."""
    history = [match for match in matches
               if match.corner_counts is not None and min(match.corner_counts) >= 0]
    if len(history) < MIN_MATCHES:
        return []

    home_mean = fmean(match.corner_counts[0] for match in history)
    away_mean = fmean(match.corner_counts[1] for match in history)
    total_mean = home_mean + away_mean
    if not home_mean or not away_mean:
        return []

    home_games = [match.corner_counts for match in history if match.home == home][-20:]
    away_games = [match.corner_counts for match in history if match.away == away][-20:]

    def relative_rate(games, side, mean):
        return (sum(score[side] for score in games) + PRIOR_MATCHES * mean) / (
            (len(games) + PRIOR_MATCHES) * mean
        )

    expected_home = home_mean * relative_rate(home_games, 0, home_mean) * relative_rate(away_games, 0, home_mean)
    expected_away = away_mean * relative_rate(away_games, 1, away_mean) * relative_rate(home_games, 1, away_mean)
    expected = expected_home + expected_away

    # Tilt the league distribution towards the matchup expectation while keeping its spread.
    counts = Counter(sum(match.corner_counts) for match in history)
    variance = sum(count * (total - total_mean) ** 2 for total, count in counts.items()) / len(history)
    if not variance:
        return [(int(total_mean), 1.0)]
    tilt = (expected - total_mean) / variance
    weights = [(total, count * math.exp(tilt * (total - total_mean)))
               for total, count in sorted(counts.items())]
    norm = sum(weight for _, weight in weights)
    return [(total, weight / norm) for total, weight in weights]
