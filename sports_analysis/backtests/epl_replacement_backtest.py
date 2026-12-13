"""Проверка вклада замен в стартовом составе АПЛ на прошлых сезонах."""

from collections import Counter
from itertools import groupby

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.football import epl
from sports_analysis.football import match_context
from sports_analysis.common import selection


REPLACEMENT_FEATURES = ("own_replacement_xg", "own_replacement_xa",
                        "opp_replacement_xg", "opp_replacement_xa")


def replacement_delta(recent, starters):
    starts, xg, xa = Counter(), Counter(), Counter()
    for own, _ in recent[-5:]:
        for player, started, expected_goals, expected_assists in own:
            if started:
                starts[player] += 1
                xg[player] += expected_goals
                xa[player] += expected_assists
    usual = {player for player, _ in starts.most_common(11)}
    if len(usual) < 11:
        return (0., 0.)
    incoming, outgoing = starters - usual, usual - starters
    # Два условных старта с одинаковым средним сглаживают короткую историю игроков.
    return tuple(
        sum((values[p] + 2 * average) / (starts[p] + 2) for p in incoming)
        - sum((values[p] + 2 * average) / (starts[p] + 2) for p in outgoing)
        for values in (xg, xa)
        for average in (sum(values.values()) / starts.total(),)
    )


def replay(rows, archive):
    context = match_context.Context(archive)
    for _, batch in groupby(rows, key=lambda row: row[0].day):
        games = list(batch)
        for match, home, away in games:
            data = archive.get((match.day, match.home, match.away))
            if data is None:
                continue
            teams = match.home, match.away
            squads = {team: {p[0] for p in side if p[1]} for team, side in zip(teams, data)}
            if any(len(squad) != 11 for squad in squads.values()):
                continue
            h, a = context.features(match.season, *teams, squads, {})
            hd, ad = (replacement_delta(context.recent[match.season, team], squads[team])
                      for team in teams)
            yield match, home + h + hd + ad, away + a + ad + hd
        for match, *_ in games:
            context.update(match)


def score(model, games):
    hits = [0, 0, 0]
    losses = [0., 0., 0.]
    for match, home, away in games:
        p = epl.probabilities(epl.goal_rate(model, home)[0], epl.goal_rate(model, away)[0])
        outcome = selection.result(match)
        hits[0] += max(epl.LABELS, key=p.get) == outcome
        losses[0] += epl.logloss(p[outcome])
        for index, line in enumerate((2.5, 3.5), 1):
            over = match.hg + match.ag > line
            probability = p[f"total_over_{line}"]
            hits[index] += (probability >= .5) == over
            losses[index] += epl.logloss(probability if over else 1 - probability)
    return hits, losses


def main():
    directory = PROJECT_ROOT / "data"
    rows, _ = epl.observations(epl.load(directory))
    rows = list(replay(rows, match_context.read_archive(directory / "fpl-context.json.gz")))
    features = epl.FEATURES + match_context.FEATURES
    totals = [[], []]
    for season in sorted({m.season for m, *_ in rows}):
        training = [row for row in rows if row[0].season < season]
        if len(training) < 100:
            continue
        games = [row for row in rows if row[0].season == season]
        baseline = [(m, h[:len(features)], a[:len(features)]) for m, h, a in training]
        models = epl.fit(baseline, features), epl.fit(training, features + REPLACEMENT_FEATURES)
        for index, model in enumerate(models):
            hits, losses = score(model, games)
            totals[index].append((len(games), hits, losses))
            print(season, len(games), ("База", "Замены")[index], hits,
                  [round(loss / len(games), 5) for loss in losses])
    for name, results in zip(("База", "Замены"), totals):
        count = sum(n for n, *_ in results)
        if count == 0:
            raise ValueError("Недостаточно матчей для хронологической проверки.")
        print(name, count, [sum(values) for values in zip(*(h for _, h, _ in results))],
              [round(sum(values) / count, 5) for values in zip(*(l for _, _, l in results))])


if __name__ == "__main__":
    main()
