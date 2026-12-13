"""Chronological score calibration for hockey lines, without assuming historical prices."""
import argparse
import gzip
import json
from datetime import datetime
from pathlib import Path
from statistics import mean

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.journals import bet_trial
from sports_analysis.hockey import khl
from sports_analysis.hockey import nhl
from sports_analysis.football.epl import distribution
from sports_analysis.hockey.hockey_report import market_code, quoted_hockey_markets


def load_seasons(root, league):
    if league == "nhl":
        seasons = []
        for year in range(2023, 2027):
            with gzip.open(root / f"{nhl.season_id(year)}.json.gz", "rt") as source:
                seasons.append(nhl.parse_results(json.load(source)))
        return seasons
    seasons = []
    for year in range(2023, 2027):
        rows = json.loads((root / f"hockey-khl-{year}.json").read_text())
        seasons.append([khl.Game(match_id, datetime.fromisoformat(start), home, away,
                                 tuple(score), status)
                        for match_id, start, home, away, score, status in rows if score is not None])
    return seasons


def forecast(game, league, seasons):
    previous, current = seasons[-2:]
    if league == "nhl":
        history = previous + current
        rates = nhl.goal_rates(game, history)
        outcome, _, home_minus, away_minus = nhl.probabilities(*rates)
        home_minus, away_minus = nhl.spread_probabilities(game, history, rates, outcome,
                                                         home_minus, away_minus)
        total_rate = sum(nhl.elo_goal_rates(game, rates, seasons))
    else:
        totals, rates, _ = khl.score_rates(game, previous, current, seasons[:-2])
        outcome, _, home_minus, away_minus = khl.probabilities(*rates)
        total_rate = sum(totals)
    over = 1 - sum(distribution(total_rate)[:6])
    return {"rates": (outcome, over, home_minus, away_minus),
            "total_rate": total_rate, "spread_rates": rates}


def compare(league, seasons):
    lines = {"total_over_4.5": None, "total_over_5.5": None,
             "total_over_6.5": None, "total_over_7.5": None,
             ("away", 0.5): None, ("away", 1.5): None,
             ("away", 2.5): None, ("away", 3.5): None}
    history = {key: [] for key in lines}
    for game in sorted(seasons[-1], key=lambda game: game.start):
        p, _ = quoted_hockey_markets(forecast(game, league, seasons), lines)
        result = bet_trial.Result(*game.score)
        for key in lines:
            won = bet_trial.settle(market_code(key), 2, 1, result)[1] == "win"
            history[key].append((p[key], won))
    print(league.upper(), "матчей", len(seasons[-1]))
    for market, rows in history.items():
        print(f"{market_code(market):24} прогноз {mean(p for p, _ in rows):.1%}"
              f" | факт {mean(win for _, win in rows):.1%}"
              f" | Brier {mean((p - win) ** 2 for p, win in rows):.4f}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nhl-archive", type=Path, default=PROJECT_ROOT / "data" / "nhl-results")
    parser.add_argument("--khl-archive", type=Path, required=True)
    args = parser.parse_args()
    compare("nhl", load_seasons(args.nhl_archive, "nhl"))
    compare("khl", load_seasons(args.khl_archive, "khl"))
