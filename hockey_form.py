"""Предматчевые признаки Elo и отдыха для хоккея."""

import math
from collections import defaultdict

ELO_FEATURES = ("базовый логарифм голов", "дома", "разница Elo",
                  "играла вчера", "соперник играл вчера", "разница дней отдыха")


def elo_features(game, rates, seasons, team_ids):
    ratings = defaultdict(lambda: 1500.0)
    last_game = {}
    day = game.start.date()
    for games in seasons:
        for team in ratings:
            ratings[team] = 1500 + 0.75 * (ratings[team] - 1500)
        for past in sorted(games, key=lambda match: match.start):
            if past.start.date() >= day:
                break
            if past.score is None:
                continue
            home, away = team_ids(past)
            expected = 1 / (1 + 10 ** ((ratings[away] - ratings[home] - 45) / 400))
            hg, ag = past.score
            actual = 1.0 if hg > ag else 0.5 if hg == ag else 0.0
            change = 16 * (actual - expected)
            ratings[home] += change
            ratings[away] -= change
            last_game[home] = last_game[away] = past.start.date()

    def features(team, rival, rate, at_home):
        team_rest, rival_rest = (
            min(5, (day - last_game[club]).days) if club in last_game else 5
            for club in (team, rival)
        )
        return (math.log(rate), at_home, (ratings[team] - ratings[rival]) / 400,
                float(team_rest == 1), float(rival_rest == 1), team_rest - rival_rest)

    home, away = team_ids(game)
    return features(home, away, rates[0], 1), features(away, home, rates[1], 0)
