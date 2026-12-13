"""Рекомендация и разбор хоккейного матча за 60 минут."""

from collections import defaultdict
from html import escape, unescape
from statistics import fmean

from sports_analysis.journals.bet_trial import Pick, recommendation_lines
from sports_analysis.football.epl import DEFAULT_MIN_EV, MIN_RECOMMENDED_ODDS, MIN_RECOMMENDED_PROBABILITY, distribution, market_label, supported_handicap, total_line
from sports_analysis.odds.khl_odds import match_prices


def eligible_picks(probabilities, prices, settlement=None):
    settlement = settlement or {}
    eligible = []
    for key, probability in probabilities.items():
        if key not in prices or not supported_handicap(market_code(key)):
            continue
        price, _ = prices[key]
        win, loss = settlement.get(key, (probability, 1 - probability))
        ev = win * (price - 1) - loss
        if price >= MIN_RECOMMENDED_ODDS and probability >= MIN_RECOMMENDED_PROBABILITY and ev >= DEFAULT_MIN_EV:
            eligible.append((ev, probability, key))
    return eligible


def best_pick(probabilities, prices, settlement=None):
    eligible = eligible_picks(probabilities, prices, settlement)
    return max(eligible, key=lambda pick: (pick[0], pick[1], prices[pick[2]][0]))[2] if eligible else None


def hockey_markets(outcome, over, home_minus, away_minus):
    home_win, draw, away_win = outcome
    return {
        "home": home_win, "draw": draw, "away": away_win, "over": over, "under": 1 - over,
        ("home", -1.5): home_minus, ("away", 1.5): 1 - home_minus,
        ("away", -1.5): away_minus, ("home", 1.5): 1 - away_minus,
    }



def market_code(key):
    if isinstance(key, tuple):
        return f"handicap_{key[0]}_{key[1]:g}"
    return {"home": "H", "draw": "D", "away": "A", "over": "total_over_5.5",
            "under": "total_under_5.5"}.get(key, key)


def margin_distribution(rates, outcome, home_minus, away_minus):
    raw = defaultdict(float)
    for home, hp in enumerate(distribution(rates[0])):
        for away, ap in enumerate(distribution(rates[1])):
            raw[home - away] += hp * ap
    # Keep the calibrated 1X2 and ±1.5 probabilities while splitting their tails.
    groups = defaultdict(list)
    for margin, probability in raw.items():
        groups[max(-2, min(2, margin))].append((margin, probability))
    home, draw, away = outcome
    weights = {-2: away_minus, -1: away - away_minus, 0: draw,
               1: home - home_minus, 2: home_minus}
    return [(margin, probability * weights[group] / mass)
            for group, values in groups.items()
            if (mass := sum(p for _, p in values)) > 0
            for margin, probability in values]


def quoted_hockey_markets(forecast, prices):
    outcome, over, home_minus, away_minus = forecast["rates"]
    probabilities = hockey_markets(outcome, over, home_minus, away_minus)
    probabilities.update(forecast.get("alternative_totals", {}))
    if "total_rate" not in forecast or "spread_rates" not in forecast:
        return probabilities, {}
    goals = list(enumerate(distribution(forecast["total_rate"])))
    margins = margin_distribution(forecast["spread_rates"], outcome, home_minus, away_minus)
    settlement = {}
    for key in prices:
        line = total_line(market_code(key))
        if line is None:
            continue
        family, side, quarters = line
        if family == "total":
            sign = 1 if side == "over" else -1
            adjusted = [(4 * g * sign, p) for g, p in goals]
            point = -quarters * sign
        elif family == "handicap":
            sign = 1 if side == "home" else -1
            adjusted = [(4 * margin * sign, p) for margin, p in margins]
            point = quarters
        else:
            continue
        parts = (point - 1, point + 1) if point % 2 else (point,)
        wins = [sum(p for g, p in adjusted if g + part > 0) for part in parts]
        losses = [sum(p for g, p in adjusted if g + part < 0) for part in parts]
        probabilities[key] = max(wins)
        settlement[key] = fmean(wins), fmean(losses)
    return probabilities, settlement

def recent_context(game, history, team_ids):
    day = game.start.date()
    fixtures = sorted(
        {match for match in history if match.score is not None and match.start.date() < day},
        key=lambda match: match.start,
    )
    teams = team_ids(game)
    teams_by_match = [(match, team_ids(match)) for match in fixtures]
    rest, scoring, sample = [], [], set()

    def average(values):
        return f"{fmean(values):.1f}".replace(".", ",")

    for slot, (team, name, venue) in enumerate(zip(teams, (game.home, game.away), ("дома", "в гостях"))):
        name = escape(name)
        previous = next((match for match, clubs in reversed(teams_by_match) if team in clubs), None)
        if previous is not None:
            days_off = (day - previous.start.date()).days - 1
            rest.append(f"{name} — последняя игра {previous.start:%d.%m}, дней без матчей {days_off}.")
        recent = [match for match, clubs in teams_by_match if clubs[slot] == team][-6:]
        if recent:
            scored = average(match.score[slot] for match in recent)
            conceded = average(match.score[1 - slot] for match in recent)
            size = len(recent)
            matches = "матч" if size == 1 else "матча" if size < 5 else "матчей"
            scoring.append(f"{name} {venue} ({size} {matches}) — забивает {scored}, пропускает {conceded}.")
            sample.update(recent)
    if sample:
        totals = [sum(match.score) for match in sample]
        scoring.append(f"Средний тотал — {average(totals)} шайбы. ТБ 5,5 прошёл в {sum(t >= 6 for t in totals)} из {len(totals)} игр.")

    blocks = []
    if rest:
        blocks.append("<b>🗓 Отдых команд</b>\n" + "\n".join(rest))
    if scoring:
        blocks.append("<b>🥅 Результативность за 60 минут</b>\n" + "\n".join(scoring))
    return "\n\n".join(blocks) + "\n\n" if blocks else ""


def hockey_forecast(game, league, outcome, over, home_minus, away_minus, *,
                    history, team_ids, form_label=None, total_label=None):
    return {"league": league, "rates": (outcome, over, home_minus, away_minus),
            "context": recent_context(game, history, team_ids),
            "form_label": form_label, "total_label": total_label}


def hockey_report(game, forecast, *, on_pick=None, on_candidates=None):
    if "error" in forecast:
        return forecast["error"]
    prices, odds_message = match_prices(game)
    if not game.available():
        return "Предматчевый прогноз на этот матч недоступен."

    prices = {key: quote for key, quote in prices.items() if supported_handicap(market_code(key))}
    probabilities, settlement = quoted_hockey_markets(forecast, prices)
    eligible = eligible_picks(probabilities, prices, settlement)

    home, away = escape(game.home), escape(game.away)
    labels = {
        "home": f"Победа «{home}»", "draw": "Ничья", "away": f"Победа «{away}»",
        "over": "Тотал больше 5,5", "under": "Тотал меньше 5,5",
        ("home", -1.5): f"Фора «{home}» (−1,5)", ("home", 1.5): f"Фора «{home}» (+1,5)",
        ("away", -1.5): f"Фора «{away}» (−1,5)", ("away", 1.5): f"Фора «{away}» (+1,5)",
    }

    labels.update({key: market_label(market_code(key)) for key in prices
                   if key in probabilities and key not in labels})

    def percent(key):
        probability = f"{probabilities[key]:.1%}".replace(".", ",")
        if key not in prices:
            return probability
        price, book = prices[key]
        return f"{probability} (кэф {price:.2f} · {escape(book)})"

    def describe(candidate):
        edge, probability, key = candidate
        return Pick(market_code(key), unescape(labels[key]), f"{prices[key][0]:.2f}", probability, edge)

    ordered = sorted(eligible, key=lambda option: (option[0], option[1], prices[option[2]][0]),
                     reverse=True)
    picks = [describe(candidate) for candidate in ordered]
    if on_candidates is not None and prices:
        on_candidates(picks)
    recommendation = "Нет подходящей ставки." if prices else "Котировки для оценки недоступны."
    if picks:
        if on_pick is not None:
            on_pick(picks[0])
        recommendation = "\n".join(recommendation_lines(picks))
    form_label, total_label = forecast["form_label"], forecast["total_label"]
    form_suffix = f" · {form_label}" if form_label else ""
    total_suffix = f" · {total_label}" if total_label else ""
    extra_totals = []
    lines = {abs(line[2]) / 4 for key in prices
             if key in probabilities and (line := total_line(market_code(key)))
             and line[0] == "total" and line[2] != 22}
    for line in sorted(lines):
        keys = (f"total_over_{line:g}", f"total_under_{line:g}")
        quotes = [f"{side} {percent(key)}" for side, key in zip(("больше", "меньше"), keys)
                  if key in prices and key in probabilities]
        line_label = f"{line:g}".replace(".", ",")
        extra_totals.append(f"{line_label} · " + " · ".join(quotes) + "\n")
    extra_spreads = []
    for key in prices:
        line = total_line(market_code(key))
        if key not in probabilities or not line or line[0] != "handicap" or abs(line[2]) == 6:
            continue
        extra_spreads.append((line[2], line[1], f"{labels[key]} · {percent(key)}"))
    spread_text = "".join(f"{line}\n" for _, _, line in sorted(extra_spreads))
    return (
        f"<b>{escape(game.title())}</b>\n{forecast['league']} · прогноз на основное время\n\n"
        f"<b>🎯 Рекомендованные ставки</b>\n{recommendation}\n\n"
        f"{forecast['context']}"
        f"<b>🏆 Исход{form_suffix}</b>\n{home} {percent('home')} · ничья {percent('draw')} · {away} {percent('away')}\n\n"
        f"<b>🥅 Тотал 5,5 шайбы{total_suffix}</b>\nБольше {percent('over')} · меньше {percent('under')}\n{''.join(extra_totals)}\n"
        f"<b>📊 Форы{form_suffix}</b>\n"
        f"{home} (−1,5) {percent(('home', -1.5))} · {away} (+1,5) {percent(('away', 1.5))}\n"
        f"{away} (−1,5) {percent(('away', -1.5))} · {home} (+1,5) {percent(('home', 1.5))}\n"
        f"{spread_text}\n"
        f"Вероятности по модели. {odds_message}"
    )
