"""Проверка одного прогноза на матч КХЛ с котировками или без них."""

import argparse
import os
import subprocess
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from operator import attrgetter

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.journals import bet_trial
from sports_analysis.hockey import khl
from sports_analysis.football.epl import MIN_RECOMMENDED_PROBABILITY, distribution, fit, market_label, spaced_sample
from sports_analysis.hockey.hockey_form import ELO_FEATURES, elo_features
from sports_analysis.hockey.hockey_report import best_pick, hockey_markets, market_code, quoted_hockey_markets
from sports_analysis.odds.khl_odds import FREE_ENV_KEY, LEAGUE_IDS, free_event_id, free_prices, free_request

API_ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


def api_key():
    if token := os.environ.get(FREE_ENV_KEY):
        return token
    config = PROJECT_ROOT / ".env"
    if config.is_file():
        for line in config.read_text(encoding="utf-8-sig").splitlines():
            name, _, value = line.partition("=")
            if name.strip() == FREE_ENV_KEY and value.strip():
                return value.strip().strip("'\"").strip()
    raise SystemExit(f"Добавьте {FREE_ENV_KEY} в .env.")


@lru_cache(maxsize=8)
def season_games(year):
    return [game for calendar in khl.season_calendars(date(year, 11, 30)) for game in calendar]


@lru_cache(maxsize=32)
def archive_events(token, day):
    return free_request(token, "games", (("date", day.isoformat()),), 0)


def settle(key, score):
    h, a = score
    if isinstance(key, tuple):
        side, handicap = key
        return (h - a if side == "home" else a - h) + handicap > 0
    return {
        "home": h > a, "draw": h == a, "away": a > h,
        "over": h + a >= 6, "under": h + a <= 5,
    }[key]


def label(game, key):
    if isinstance(key, tuple):
        side, handicap = key
        team = game.home if side == "home" else game.away
        return f"Фора {team} ({handicap:+g})"
    return {"home": f"Победа {game.home}", "draw": "Ничья", "away": f"Победа {game.away}",
            "over": "ТБ 5,5", "under": "ТМ 5,5"}[key]


def run(token, start, end):
    counts = Counter()
    trained_through = date.fromisoformat(khl.load_elo_model()["last_training_date"])
    if start <= trained_through:
        raise SystemExit(f"Выберите даты после {trained_through:%d.%m.%Y}, когда закончилась обучающая выборка.")
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        year = day.year - (day.month < 8)
        previous, current = season_games(year - 1), season_games(year)
        older = [season_games(y) for y in range(khl.ELO_HISTORY_START, year - 1)]
        if not previous or not current or any(not games for games in older):
            raise SystemExit(f"История КХЛ для {day:%d.%m.%Y} неполная.")
        for game in sorted((g for g in current if g.start.date() == day and g.score is not None),
                           key=lambda g: g.start):
            counts["played"] += 1
            utc_day = game.start.astimezone(timezone.utc).date()
            try:
                events = archive_events(token, utc_day)
                event_id = free_event_id(events, game, datetime.now(timezone.utc), historical=True)
                odds = free_request(token, "odds", (("game", event_id),), 0) if event_id is not None else []
                prices = free_prices(odds, event_id, LEAGUE_IDS["khl"])
            except API_ERRORS:
                prices = {}
            if not prices:
                counts["no_odds"] += 1
                continue
            try:
                base, rates, _ = khl.score_rates(game, previous, current, older)
            except ValueError:
                counts["no_model"] += 1
                continue
            outcome, _, hm, am = khl.probabilities(*rates)
            total_rate = sum(base)
            over = 1 - sum(distribution(total_rate)[:6])
            probabilities, settlement = quoted_hockey_markets(
                {"rates": (outcome, over, hm, am), "total_rate": total_rate, "spread_rates": rates}, prices)
            key = best_pick(probabilities, prices, settlement)
            if key is None:
                counts["no_pick"] += 1
                continue
            market = market_code(key)
            price, bookmaker = prices[key]
            h, a = game.score
            profit, state, _ = bet_trial.settle(market, Decimal(str(price)), 100, bet_trial.Result(h, a))
            counts["picks"] += 1
            counts[state] += 1
            counts["profit_cents"] += profit
            print(f"{day:%d.%m} | {game.home} — {game.away} | {market_label(market)} | "
                  f"{price:.2f} {bookmaker} | {probabilities[key]:.1%} | {h}:{a} | {state}")
    print(f"Матчей завершено: {counts['played']}. Без линии: {counts['no_odds']}. "
          f"Без расчёта: {counts['no_model']}. Пропуск по фильтрам: {counts['no_pick']}.")
    if counts["picks"]:
        wins = counts["win"] + counts["half_win"]
        decisions = counts["picks"] - counts["push"]
        roi = counts["profit_cents"] / (10000 * counts["picks"])
        print(f"Выигрыши: {wins} из {decisions} решений. Возвраты: {counts['push']}. ROI: {roi:+.1%}.")
    else:
        print("Подходящих ставок для оценки точности нет.")
    return counts


@dataclass(frozen=True)
class TrainingScore:
    day: date
    hg: int
    ag: int


def year_of(day):
    return day.year - (day.month < 8)


def completed(year):
    return sorted((game for game in season_games(year) if game.score is not None),
                  key=lambda game: game.start)


def training_rows(year, calendar):
    prior = calendar.get(year - 1, [])
    current = calendar[year]
    older = [calendar[y] for y in range(khl.ELO_HISTORY_START, year - 1)]
    history = prior + current
    seasons = [*older, prior, current]
    for game in current:
        try:
            rates = khl.goal_rates(game, history)
        except ValueError:
            continue
        home, away = elo_features(game, rates, seasons, attrgetter("home", "away"))
        yield TrainingScore(game.start.date(), *game.score), home, away


def run_without_odds(start, end, *, show_picks=False):
    first, last = year_of(start), year_of(end)
    calendar = {year: completed(year) for year in range(khl.ELO_HISTORY_START, last + 1)}
    if any(not games for games in calendar.values()):
        raise SystemExit("Архив результатов КХЛ неполный.")
    saved_model = khl.load_elo_model()
    saved_cutoff = date.fromisoformat(saved_model["last_training_date"])
    totals = Counter()
    by_market = Counter()
    for year in range(first, last + 1):
        previous, current = calendar[year - 1], calendar[year]
        older = [calendar[y] for y in range(khl.ELO_HISTORY_START, year - 1)]
        games = [g for g in current if start <= g.start.date() <= end]
        if not games:
            continue
        if games[0].start.date() > saved_cutoff:
            model = saved_model
        else:
            rows = [row for y in range(khl.ELO_HISTORY_START, year) for row in training_rows(y, calendar)]
            model = fit(rows, ELO_FEATURES)
        counts = Counter()
        for game in spaced_sample(games, year):
            counts["played"] += 1
            try:
                outcome, over, hm, am, _ = khl.forecast_markets(game, previous, current, older, model=model)
            except ValueError:
                counts["no_model"] += 1
                continue
            probabilities = hockey_markets(outcome, over, hm, am)
            key = max(probabilities, key=probabilities.__getitem__)
            if probabilities[key] < MIN_RECOMMENDED_PROBABILITY:
                counts["no_pick"] += 1
                continue
            hit = settle(key, game.score)
            counts["picks"] += 1
            counts["hits"] += hit
            counts["baseline"] += settle(("home", 1.5), game.score)
            market = key[1] if isinstance(key, tuple) else key
            by_market[market, "picks"] += 1
            by_market[market, "hits"] += hit
            if show_picks:
                h, a = game.score
                print(f"{game.start:%d.%m.%Y} | {game.home} — {game.away} | {label(game, key)} | "
                      f"{probabilities[key]:.1%} | {h}:{a} | {'зашла' if hit else 'не зашла'}")
        totals.update(counts)
        print(f"{year}/{(year + 1) % 100:02d} | {counts['hits']} из {counts['picks']} | "
              f"без расчёта {counts['no_model']} | ниже порога {counts['no_pick']}")
    n = totals["picks"]
    if n:
        print(f"Всего: {totals['hits']} из {n} ({totals['hits'] / n:.1%}).")
        print(f"Всегда хозяева +1,5 на тех же играх: {totals['baseline']} из {n} ({totals['baseline'] / n:.1%}).")
    else:
        print("Подходящих прогнозов для оценки точности нет.")
    market_labels = {1.5: "Фора +1,5", -1.5: "Фора −1,5", "home": "П1", "draw": "Ничья",
                     "away": "П2", "over": "ТБ 5,5", "under": "ТМ 5,5"}
    for key, name in market_labels.items():
        total = by_market[key, "picks"]
        if total:
            print(f"{name}: {by_market[key, 'hits']} из {total}.")
    return totals


def main():
    today = datetime.now(khl.MSK).date()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-odds", action="store_true", help="выбирать по вероятности без котировок")
    parser.add_argument("--show-picks", action="store_true", help="показать выбор по каждому матчу в тесте без котировок")
    parser.add_argument("--from", type=date.fromisoformat, dest="start")
    parser.add_argument("--to", type=date.fromisoformat, dest="end", default=today - timedelta(days=1))
    args = parser.parse_args()
    start = args.start
    if start is None:
        start = date(year_of(args.end) - 2, 8, 1) if args.no_odds else today - timedelta(days=7)
    if not start <= args.end < today:
        parser.error("Нужен диапазон завершившихся дат по Москве.")
    if args.no_odds:
        if year_of(start) <= khl.ELO_HISTORY_START:
            parser.error("Для теста без котировок доступны сезоны с 2024/25.")
        run_without_odds(start, args.end, show_picks=args.show_picks)
    else:
        run(api_key(), start, args.end)


if __name__ == "__main__":
    main()
