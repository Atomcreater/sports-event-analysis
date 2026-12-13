"""Telegram-интерфейс к предматчевым прогнозам по футболу, НХЛ и КХЛ."""
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache
from datetime import date, datetime, timedelta
from decimal import Decimal
from html import escape, unescape
from pathlib import Path
from tempfile import gettempdir
from threading import Event, Lock, Thread
from zoneinfo import ZoneInfo

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.telegram.analysis_cache import AnalysisCache
from sports_analysis.telegram import bot_assistant
from sports_analysis.journals import bet_receipt
from sports_analysis.journals import bet_trial
from sports_analysis.football import cup_model
from sports_analysis.odds import espn_odds
from sports_analysis.football import ucl_lineups
from sports_analysis.football import ucl_league_rating
from sports_analysis.football import ucl_squad_model
from sports_analysis.odds import championat_odds
from sports_analysis.odds import fonbet_odds
from sports_analysis.football import football_live
from sports_analysis.hockey import khl
from sports_analysis.journals import live_trial
from sports_analysis.hockey import nhl
from sports_analysis.basketball import nba
from sports_analysis.odds import odds_search
from sports_analysis.odds.khl_odds import ENV_KEY as KHL_ODDS_KEY, FREE_ENV_KEY as API_SPORTS_KEY
from sports_analysis.odds.khl_odds import team_key as khl_team_key
from sports_analysis.odds.bookmaker_odds import OddsHTTPError, fetch_totals
from sports_analysis.football.clubs import club_key, russian_name
from sports_analysis.football.competitions import COMPETITIONS, DOMESTIC_CUPS, UEFA_CLUB_LEAGUES, espn_scoreboard
from sports_analysis.football.epl import (DEFAULT_MIN_EV, LABELS, MIN_RECOMMENDED_PROBABILITY, load, market_candidates, market_label, no_vig, pick_priority,
                 prematch_probabilities, probabilities, quoted_probabilities, supported_handicap, total_line)
from sports_analysis.hockey.hockey_report import hockey_report
from sports_analysis.football.match_context import download

ROOT = PROJECT_ROOT
MSK = ZoneInfo("Europe/Moscow")
TODAY = "Матчи сегодня"
OTHER_DATES = "Другие даты"
SIGNALS_MENU = "Сигналы"
PREVIEW_HOUR = 12
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
SPORTS = {"football": "⚽ Футбол", "nhl": "🏒 НХЛ", "khl": "🏒 КХЛ", "nba": "🏀 НБА"}
HOCKEY = {"nhl": nhl, "khl": khl}
OTHER_LEAGUES = {**HOCKEY, "nba": nba}
HOCKEY_EMOJI = json.loads(Path(__file__).with_name("hockey_emoji.json").read_text(encoding="utf-8"))
LEAGUES = {
    "rpl": ("rus.1", "РПЛ"),
    "epl": ("eng.1", "АПЛ"), "bundesliga": ("ger.1", "Бундеслига"),
    "laliga": ("esp.1", "Ла Лига"), "serie-a": ("ita.1", "Серия А"),
    "ligue-1": ("fra.1", "Лига 1"), "ucl": ("uefa.champions", "Лига чемпионов"),
    "uel": ("uefa.europa", "Лига Европы"),
    "uecl": ("uefa.europa.conf", "Лига конференций"),
    **{key: (cup.scoreboard, cup.name) for key, cup in DOMESTIC_CUPS.items()},
}
FOOTBALL_GROUPS = {
    "ru": ("🇷🇺 Россия", ("rpl",)),
    "eng": ("🏴󠁧󠁢󠁥󠁮󠁧󠁿 Англия", ("epl",)),
    "de": ("🇩🇪 Германия", ("bundesliga",)),
    "es": ("🇪🇸 Испания", ("laliga",)),
    "it": ("🇮🇹 Италия", ("serie-a",)),
    "fr": ("🇫🇷 Франция", ("ligue-1",)),
    "uefa": ("🔵🟠🟢 Еврокубки", UEFA_CLUB_LEAGUES),
}
FOOTBALL_GROUPS = {
    code: (name, leagues + tuple(key for key, cup in DOMESTIC_CUPS.items() if cup.league in leagues))
    for code, (name, leagues) in FOOTBALL_GROUPS.items()
}
FOOTBALL_GROUP_BY_LEAGUE = {
    league: code for code, (_, leagues) in FOOTBALL_GROUPS.items() for league in leagues
}
HEADINGS = {"Форма в национальных лигах": "📊 Форма в национальных лигах", "Форма в текущем турнире": "📈 Форма в текущем турнире", "Новости состава (FPL)": "🩺 Новости состава (FPL)", "1X2": "🏆 Исход матча", "Тоталы": "⚽ Тоталы", "Фора (0)": "📊 Фора (0)",
            "Последние матчи во всех турнирах": "📋 Последние матчи во всех турнирах",
            "Обе забьют": "🎯 Обе забьют", "Первый тайм": "⏱ Первый тайм",
            "Второй тайм": "⏱ Второй тайм",
            "Жёлтые карточки": "🟨 Жёлтые карточки", "Угловые": "🚩 Угловые"}


@dataclass(frozen=True)
class Match:
    league: str
    id: str
    start: datetime
    home: str
    away: str
    status: str
    neutral: bool = False

    def title(self):
        return f"{self.start:%H:%M} МСК · {russian_name(self.home)} — {russian_name(self.away)}"

    def available(self):
        return self.status == "STATUS_SCHEDULED" and self.start > datetime.now(MSK)


def schedule(league, day):
    # Диапазон учитывает разницу между календарём поставщика и сутками в Москве.
    events = {}
    for source_day in (day - timedelta(days=1), day):
        raw = download(espn_scoreboard(league, source_day))
        for event in json.loads(raw)["events"]:
            events[event["id"]] = event
    games = []
    for event in events.values():
        start = datetime.fromisoformat(event["date"].replace("Z", "+00:00")).astimezone(MSK)
        if start.date() != day:
            continue
        comp = event["competitions"][0]
        teams = {c["homeAway"]: c["team"]["displayName"] for c in comp["competitors"]}
        games.append(Match(league, event["id"], start, teams["home"], teams["away"],
                           comp["status"]["type"]["name"], bool(comp.get("neutralSite"))))
    return games


def football_forecast(game, *, live=False):
    cup = DOMESTIC_CUPS.get(game.league)
    model_league = cup.league if cup else game.league
    comp = COMPETITIONS[model_league]
    day = game.start.astimezone(ZoneInfo(comp.timezone)).date()
    if cup:
        return cup_forecast(game, day, refresh=not live)

    directory = ROOT / "data"
    if model_league != "epl":
        directory /= model_league
    history = [match for match in load(directory, comp.division) if match.day < day]
    names = {club_key(team): team for match in history for team in (match.home, match.away)}
    home, away = (names.get(club_key(team)) for team in (game.home, game.away))
    if not home or not away:
        return {"error": "Не удалось сопоставить команды с архивом результатов."}

    cmd = [sys.executable, "epl.py", "--league", model_league, "predict", day.isoformat(), home, away,
           "--kickoff", game.start.isoformat(), "--report", "--forecast-json"]
    if not live:
        cmd.append("--refresh")
        if model_league in UEFA_CLUB_LEAGUES:
            cmd.extend(["--event-id", str(game.id)])
    if model_league == "epl":
        cmd.extend(["--model", "context-model.json", "--context-archive", "data/fpl-context.json.gz"])
    result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=150, check=True)
    label = "FORECAST_JSON "
    payload = next((line[len(label):] for line in result.stderr.splitlines() if line.startswith(label)), None)
    if payload is None:
        raise ValueError("Модель не вернула вероятности рынков")
    _, *details = result.stdout.strip().splitlines()
    return dict(json.loads(payload), home=home, away=away, details=details)


def cup_forecast(game, day, *, refresh=True):
    model = cup_model.CupModel(game.league)
    for match in cup_model.history(ROOT / "data", game.league, day, refresh=refresh):
        model.update(match)
    home, away = game.home, game.away
    rates = model.forecast(day, home, away, game.neutral)
    if rates is None:
        return {"error": "Для кубковой модели нужны результаты обеих команд. В архиве пока не хватает данных."}
    p = probabilities(*rates)
    tiers = {team: model.current_tier(team, day) for team in (home, away)}
    missing_tiers = [team for team, tier in tiers.items() if tier is None]
    counts = [sum((day - match.day).days <= 365 for match in model.recent_games[club_key(team)])
              for team in (home, away)]
    details = [
        "Уровни чемпионатов в этом сезоне · " + " · ".join(
            f"{team}: {tier if tier is not None else 'нет данных'}" for team, tier in tiers.items()),
        f"За последние 12 месяцев в архиве: {home} — {counts[0]}, {away} — {counts[1]} матчей.",
        "", "1X2", f"Победа {home} {p['H']:.1%} | ничья {p['D']:.1%} | победа {away} {p['A']:.1%}.",
        "", "Тоталы", f"Ожидаемые голы {rates[0]:.2f} — {rates[1]:.2f}. "
        f"ТБ 2,5 — {p['total_over_2.5']:.1%}, ТМ 2,5 — {p['total_under_2.5']:.1%}.",
        f"ТБ 3,5 — {p['total_over_3.5']:.1%}, ТМ 3,5 — {p['total_under_3.5']:.1%}.",
        f"ИТ меньше 1,5 у {home} — {p['home_under_1.5']:.1%}, у {away} — {p['away_under_1.5']:.1%}.",
        "", "Фора (0)", f"Выигрыш у {home} — {p['H']:.1%}, у {away} — {p['A']:.1%}. "
        f"Вероятность возврата при ничьей — {p['D']:.1%}.",
        "", "Обе забьют", f"Да {p['btts_yes']:.1%} | нет {p['btts_no']:.1%}.",
    ]
    return {"rates": rates, "home": home, "away": away, "details": details, "extra": {},
            "missing_cup_tiers": missing_tiers}


# Recent held-out results do not consistently beat the previous season's league rates.
FOOTBALL_RESEARCH_PREFIXES = ("half1_", "half2_", "corners_")
FOOTBALL_MARKET_GROUPS = (
    ("Исход", tuple(LABELS)),
    ("Тотал матча", ("total_over_2.5", "total_under_2.5", "total_over_3.5", "total_under_3.5")),
    ("Фора", ("handicap_home_-0.5", "handicap_away_0.5", "handicap_home_0.5", "handicap_away_-0.5")),
    ("ИТ хозяев", tuple(f"home_over_{line}.5" for line in range(3))),
    ("ИТ гостей", tuple(f"away_over_{line}.5" for line in range(3))),
    ("Обе забьют", ("btts_yes", "btts_no")),
    ("Первый тайм", ("half1_over_0.5", "half1_over_1.5")),
    ("Второй тайм", ("half2_over_0.5", "half2_over_1.5")),
    ("Угловые", ("corners_over_8.5", "corners_under_8.5",
                 "corners_over_9.5", "corners_under_9.5",
                 "corners_over_10.5", "corners_under_10.5")),
)


FOOTBALL_PAID_MARKETS = frozenset({
    "team_totals", "alternate_team_totals", "btts", "totals_h1", "alternate_totals_h1",
    "totals_h2", "alternate_totals_h2", "alternate_totals_corners",
    "alternate_spreads", "alternate_totals",
})


def the_odds_football_prices(game):
    cup = DOMESTIC_CUPS.get(game.league)
    comp = COMPETITIONS[cup.league if cup else game.league]
    day = game.start.astimezone(ZoneInfo(comp.timezone)).date()
    if cup:
        comp = replace(comp, sport=cup.odds_sport)
    prices, books = {}, {}
    try:
        for key, price, book, _ in fetch_totals(
                day, game.home, game.away, "eu" if game.league == "rpl" else "uk",
                competition=comp, expanded=True, extras_only=True, include_cards=False,
                requested_markets=FOOTBALL_PAID_MARKETS):
            if key.startswith(("home_", "away_", "btts_", "half1_", "half2_", "corners_", "total_", "handicap_")):
                if price > prices.get(key, 0):
                    prices[key], books[key] = price, book
    except (ValueError, OSError) as error:
        reason = ("не хватает квоты The Odds API" if isinstance(error, OddsHTTPError)
                  and error.quota_exceeded else "источник временно недоступен")
        return {}, {}, [f"Расширенная линия · {reason}."]
    return prices, books, []


def football_prices(game, forecast, full, *, save_outcomes=None):
    book = "DraftKings через ESPN"
    try:
        prices = dict(espn_odds.football_prices(game))
        notices = [f"Котировки · {book}."] if prices else []
    except (OSError, ValueError, KeyError, TypeError):
        prices, notices = {}, ["Источник ESPN временно недоступен."]
    market_line = dict(prices)
    books = dict.fromkeys(prices, book)
    if game.league == "rpl":
        if not LABELS.keys() <= prices.keys():
            try:
                outcomes = championat_odds.football_prices(game)
            except (OSError, ValueError):
                outcomes = {}
            if LABELS.keys() <= outcomes.keys():
                prices.update(outcomes)
                books.update(dict.fromkeys(outcomes, "Чемпионат"))
                market_line, book = outcomes, "Чемпионат"
                notices.append("Коэффициенты 1X2 · Чемпионат.")
    try:
        fallback = fonbet_odds.football_prices(game)
    except (OSError, EOFError, ValueError, KeyError, TypeError):
        fallback = {}
    if fallback:
        if not LABELS.keys() <= market_line.keys() and LABELS.keys() <= fallback.keys():
            market_line, book = fallback, "Фонбет"
        for key, price in fallback.items():
            if key not in prices:
                prices[key], books[key] = price, "Фонбет"
        notices.append("Основные форы и тоталы · Фонбет.")
        if any(key.startswith(("home_", "away_")) for key in fallback):
            notices.append("Индивидуальные тоталы голов · Фонбет.")
    if full and os.environ.get("ODDS_API_KEY"):
        extra_prices, extra_books, extra_notices = the_odds_football_prices(game)
        for key, price in extra_prices.items():
            if key not in prices:
                prices[key], books[key] = price, extra_books[key]
        notices.extend(extra_notices)
    prices = {key: price for key, price in prices.items() if supported_handicap(key)}
    rates = forecast["rates"]
    baseline = prematch_probabilities(game.league, *rates)
    if squad_total := forecast.get("squad_total"):
        baseline.update(squad_total)
        notices.append("Тотал 3,5 · состав и подтверждённые потери учтены в вероятностях.")
    if outcome_rating := forecast.get("ucl_outcomes"):
        ucl_league_rating.apply_outcomes(baseline, outcome_rating)
        notices.append("Исходы · межлиговый Elo для команды с короткой историей турнира.")
    if save_outcomes and game.league == "epl" and LABELS.keys() <= market_line.keys():
        captured_at = time.time()
        local_day = game.start.astimezone(ZoneInfo(COMPETITIONS["epl"].timezone)).date()
        try:
            save_outcomes(game, captured_at, {
                "day": local_day.isoformat(), "home": forecast["home"], "away": forecast["away"],
                "current": {key: baseline[key] for key in LABELS},
                "quotes": [market_line[key] for key in LABELS],
            })
        except sqlite3.Error as error:
            print(f"Снимок исходов АПЛ: {type(error).__name__}.", file=sys.stderr)
    quotes = [(key, price, "", "") for key, price in prices.items()]
    quoted, settlement = quoted_probabilities(baseline, quotes, *rates, forecast["extra"], league=game.league)
    mixed_outcomes = None
    if game.league == "epl" and LABELS.keys() <= market_line.keys():
        market_prices = [market_line[key] for key in LABELS]
        if all(math.isfinite(price) and price > 1 for price in market_prices):
            mixed_outcomes = {key: (baseline[key] + market) / 2
                              for key, market in zip(LABELS, no_vig(market_prices))}
            quoted.update(mixed_outcomes)
            notices.append(f"1X2 АПЛ · 50% модель, 50% рынок без маржи ({book}).")
    market_groups = []
    if full:
        display_quotes = quotes + [(key, None, "", "") for _, keys in FOOTBALL_MARKET_GROUPS for key in keys]
        display_probabilities, display_settlement = quoted_probabilities(
            quoted, display_quotes, *rates, forecast["extra"], league=game.league)
        display_settlement.update(settlement)
        for label, keys in FOOTBALL_MARKET_GROUPS:
            prefix = {"Тотал матча": "total_", "Фора": "handicap_", "ИТ хозяев": "home_",
                      "ИТ гостей": "away_", "Первый тайм": "half1_", "Второй тайм": "half2_",
                      "Угловые": "corners_"}.get(label)
            if prefix:
                keys = tuple(dict.fromkeys((*keys, *(key for key in prices if key.startswith(prefix)))))
            rows = []
            for key in keys:
                probability, price = display_probabilities.get(key), prices.get(key)
                edge = None
                if probability is not None and price is not None:
                    win, loss = display_settlement.get(key, (probability, 1 - probability))
                    edge = win * (price - 1) - loss
                rows.append((market_label(key), probability, price, books.get(key), edge))
            market_groups.append((label, rows))
    supported = [key for key in prices if key in quoted]
    candidate_quotes = [quote for quote in quotes if not quote[0].startswith(FOOTBALL_RESEARCH_PREFIXES)]
    if missing_tiers := forecast.get("missing_cup_tiers"):
        candidate_quotes = []
        teams = ", ".join(russian_name(team) for team in missing_tiers)
        notices.append(f"Приблизительный прогноз. В архиве нет дивизиона на этот сезон · {teams}.")
    candidates = market_candidates(quoted, candidate_quotes, DEFAULT_MIN_EV, settlement) if supported else None
    if not supported and not notices:
        notices.append("У букмекеров нет доступных котировок для проверки.")
    available = [(market_label(key), prices[key]) for key in supported]
    return {"candidates": candidates, "notices": notices, "available": available, "mixed_outcomes": mixed_outcomes,
            "market_groups": market_groups,
            "incomplete": candidates is None
            or any("недоступен" in note or "квоты" in note for note in notices)}


def football_news(game, now):
    try:
        summary = espn_odds.match_summary(game.league, game.id)
        match = summary["header"]["competitions"][0]
        if str(match["id"]) != str(game.id):
            return []
        teams = {str(side["team"]["id"]) for side in match["competitors"]}
        articles = summary.get("news", {}).get("articles", [])
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return []
    news = []
    for article in articles:
        try:
            stamp = datetime.fromisoformat(article["published"])
            if not now - timedelta(days=7) <= stamp <= now:
                continue
            related = {str(tag.get("teamId")) for tag in article.get("categories", []) if tag.get("type") == "team"}
            url = article["links"]["web"]["href"]
            if not related & teams or not re.match(r"https?://www\.espn\.com/soccer/(?:story|report)/", url):
                continue
            title = article["headline"][:180]
        except (ValueError, KeyError, TypeError):
            continue
        url = url.replace("http://", "https://", 1)
        if all(link != url for _, link, _ in news):
            news.append((title, url, stamp.astimezone(MSK).strftime("%d.%m")))
        if len(news) == 2:
            break
    return news


def format_football_markets(game, groups, notices):
    lines = [f"<b>{escape(game.title())}</b>"]
    for title, markets in groups:
        lines.extend(("", f"<b>{title}</b>"))
        for label, probability, price, book, edge in markets:
            parts = [label]
            parts.append(f"{probability:.1%}" if probability is not None else "нет данных модели")
            if price is None:
                parts.append("нет котировки")
            else:
                parts.append(f"кэф {price:.2f}" + (f" · {book}" if book else ""))
                if edge is not None:
                    parts.append(f"EV {edge:+.1%}")
            lines.append(escape(" · ".join(parts)))
    lines.extend(("", "Таймы и угловые · экспериментальные оценки вне отбора ставок."))
    lines.extend(escape(note) for note in notices)
    return "\n".join(lines)


def format_ucl_squads(squads, league="ucl"):
    tournament = {"ucl": "ЛЧ", "uel": "ЛЕ", "uecl": "ЛК"}[league]
    lines = []
    for team in squads["teams"]:
        status = "Стартовый состав · ESPN" if team["confirmed"] else "Ожидаемый состав · UEFA"
        lines.extend(("", f"<b>👥 {escape(russian_name(team['team']))}</b>",
                      f"{status} · {escape(', '.join(team['players']))}" if team["players"]
                      else "Стартовый состав пока недоступен."))
        for label, key in (("Вне состава", "out"), ("Под вопросом", "doubtful")):
            value = team[key]
            state = "нет по сводке UEFA" if value and value.casefold() == "none" else value
            lines.append(f"{label} · {escape(state or 'сведения не опубликованы')}.")
        if team["changes"] is not None:
            lines.append(f"Изменения в старте с прошлого матча {tournament} · {team['changes']} из 11.")
        elif team["overlap"] is not None:
            lines.append(f"В ожидаемом старте найдено совпадений с прошлым стартом в {tournament} · {team['overlap']} из 11.")
        else:
            lines.append(f"Сравнение с предыдущим стартом {tournament} пока недоступно.")
    if source := squads.get("source"):
        lines.append(f'<a href="{escape(source)}">Сводка UEFA по составам и потерям</a>')
    return lines


def format_report(game, forecast, pick, notices, available, *, mixed_outcomes=None, candidates=None,
                  squads=None):
    lines = [f"<b>{escape(game.title())}</b>"]
    if cup := DOMESTIC_CUPS.get(game.league):
        lines.append(f"{escape(cup.name)} · прогноз на 90 минут по матчам кубка и чемпионатов")
    if squads is not None:
        lines.extend(format_ucl_squads(squads, game.league))
    lines.extend(("", "<b>🎯 Рекомендованные ставки</b>"))
    if pick:
        lines.extend(bet_trial.recommendation_lines(candidates or [pick]))
    else:
        lines.append("Нет подходящей ставки." if available else "Котировки для оценки недоступны.")
    lines.extend(escape(note) for note in notices)
    if available:
        lines.extend(("", "<b>Коэффициенты</b>"))
        quotes = [f"{escape(label)} {price:.2f}" for label, price in available[:7]]
        lines.extend(" · ".join(quotes[i:i + 3]) for i in range(0, len(quotes), 3))
    if stamp := forecast.get("calculated_at"):
        lines.append(f"Статистика рассчитана {datetime.fromisoformat(stamp).astimezone(MSK):%d.%m в %H:%M} МСК.")
    translations = {forecast["home"]: russian_name(game.home), forecast["away"]: russian_name(game.away)}
    for index, line in enumerate(forecast["details"]):
        if squad_total := forecast.get("squad_total"):
            if line.startswith("ТБ 3,5 — "):
                line = (f"ТБ 3,5 — {squad_total['total_over_3.5']:.1%}, "
                        f"ТМ 3,5 — {squad_total['total_under_3.5']:.1%} с учётом состава.")
            if line == "Новости и предполагаемые составы не включены в численный прогноз.":
                continue
        if mixed_outcomes and index and forecast["details"][index - 1] == "1X2":
            line = (f"Победа {forecast['home']} {mixed_outcomes['H']:.1%} | "
                    f"ничья {mixed_outcomes['D']:.1%} | победа {forecast['away']} {mixed_outcomes['A']:.1%}.")
        if line in HEADINGS:
            lines.append(f"<b>{HEADINGS[line]}</b>")
        else:
            for name in sorted(translations, key=len, reverse=True):
                line = line.replace(name, translations[name])
            lines.append(escape(line))
    if game.league == "epl" and "Новости состава (FPL)" in forecast["details"]:
        lines.append('<a href="https://www.premierleague.com/en/latest-player-injuries">Сводка травм АПЛ</a>')
    if news := forecast.get("news"):
        lines.extend(("", "<b>📰 Новости команд · ESPN</b>"))
        lines.extend(f'{stamp} · <a href="{escape(url)}">{escape(title)}</a>' for title, url, stamp in news)
    return "\n".join(lines)


@lru_cache(maxsize=64)
def live_baseline(game):
    return football_forecast(game, live=True).get("rates")


def build_live_report(game):
    return analyse_live(game)[0]


def analyse_live(game, *, signal_source=None):
    automatic = signal_source is not None
    fonbet = game.league in UEFA_CLUB_LEAGUES
    summary = espn_odds.fresh_summary(game.league, game.id)
    state = football_live.parse_state(game, summary)
    if state is None:
        return "Лайв-разбор доступен в основное время футбольного матча.", None

    sport = (DOMESTIC_CUPS[game.league].odds_sport if game.league in DOMESTIC_CUPS
             else COMPETITIONS[game.league].sport)
    advice, probabilities = None, None
    observed_at = datetime.now(MSK)
    quotes_for_log = []
    note = "Для расчёта нужны минута до 90-й и подтверждение, что обе команды играют без удалений."
    if state.can_price:
        try:
            baseline = live_baseline(game)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            baseline = None
        if baseline is None:
            note = "Не удалось получить базовую оценку команд. Доступна статистика матча."
        else:
            rates = football_live.remaining_rates(state, baseline)
            probabilities, _ = football_live.live_probabilities(state.score, rates, ())
            now = datetime.now(MSK)
            if football_live.recent_goal(summary, now):
                note = "Недавно изменился счёт. Обнови разбор после обновления линии."
            else:
                try:
                    if fonbet:
                        event = (signal_source or fonbet_odds.live_snapshot)()
                    else:
                        event, note = football_live.live_event(game, sport)
                    if event is not None:
                        summary = espn_odds.fresh_summary(game.league, game.id)
                        check = football_live.parse_state(game, summary)
                        if check is None or not check.can_price or (check.score, check.phase) != (state.score, state.phase):
                            return "Состояние матча изменилось во время запроса. Обнови лайв-разбор.", None
                        state = check
                        rates = football_live.remaining_rates(state, baseline)
                        probabilities, _ = football_live.live_probabilities(state.score, rates, ())
                        checked_at = datetime.now(MSK)
                        observed_at = checked_at
                        if football_live.recent_goal(summary, checked_at):
                            note = "Недавно изменился счёт. Обнови разбор после обновления линии."
                        else:
                            if fonbet:
                                quotes = fonbet_odds.live_quotes(event, game, state.score, checked_at,
                                                                football_live.MAX_QUOTE_AGE)
                            else:
                                quotes = list(football_live.fresh_quotes(event, game, checked_at))
                            advice, has_quotes = football_live.best_live_pick(state, rates, quotes, signal=automatic)
                            values, settlement = football_live.live_probabilities(state.score, rates, quotes)
                            quotes_for_log = live_trial.timed_prices(quotes, values, settlement)
                            note = "Нет подходящей ставки" if has_quotes else "Нет свежей линии на открытые рынки."
                except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                    note = "Лайв-коэффициенты временно недоступны."

    if automatic and not advice:
        return "", None
    decision = None
    if advice:
        pick, book, stamp = advice
        decision = pick | {"book": book, "updated_at": stamp.isoformat()}
    try:
        live_trial.record(game, observed=observed_at, model="football-poisson-remaining-v1",
                          phase=state.phase, clock=state.clock, score=state.score, minutes=90,
                          quotes=quotes_for_log, decision=decision, reason="лайв-сигнал" if automatic else ("выбран исход" if decision else note))
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"Журнал лайва недоступен ({type(error).__name__}).", file=sys.stderr, flush=True)

    lines = [f"<b>{escape(game.title())}</b>",
             f"🔴 {escape(state.clock)} · <b>{state.score[0]}:{state.score[1]}</b>",
             "", "<b>Лучшая ставка сейчас</b>"]
    if advice:
        pick, book, stamp = advice
        timestamp_label = "Время снимка" if fonbet else "Обновление линии"
        lines.append(f"<blockquote><b>{escape(pick['label'])}</b>\n"
                     f"Кэф {escape(pick['odds'])} · {escape(book)}\n{timestamp_label} {stamp.astimezone(MSK):%H:%M:%S} МСК\n"
                     f"Вероятность {pick['probability']:.1%} · расчётная доходность {pick['expected_value']:+.1%}"
                     "</blockquote>")
    else:
        lines.append(escape(note or "Свежих лайв-коэффициентов для оценки нет."))
    stats = []
    for key, title in (("totalShots", "Удары"), ("shotsOnTarget", "В створ"), ("wonCorners", "Угловые"),
                       ("yellowCards", "Жёлтые карточки"), ("redCards", "Удаления")):
        home, away = state.stat(key)
        if home is not None and away is not None:
            stats.append(f"{title} · {home} — {away}")
    if stats:
        lines.extend(("", "<b>Статистика ESPN</b>", "<blockquote>" + "\n".join(stats) + "</blockquote>"))
    if probabilities:
        lines.extend(("", "<b>Оценка на 90 минут · экспериментальная</b>",
                      f"П1 {probabilities['H']:.1%} · X {probabilities['D']:.1%} · П2 {probabilities['A']:.1%}"))
    return "\n".join(lines), advice


def build_nhl_live_report(game):
    rates = live_trial.nhl_rates(game)
    board = live_trial.nhl_board(game, live_trial.nhl_state(game))
    if board is None:
        return "Лайв-разбор НХЛ доступен в основное время матча."
    period, clock, score = board
    observed = datetime.now(MSK)
    outcomes = live_trial.nhl_outcomes(score, period, clock, rates)
    quotes = []
    try:
        market = live_trial.checked_nhl_prices(game, period, clock, score, observed)
    except (OSError, sqlite3.Error) as error:
        print(f"Линия НХЛ недоступна ({type(error).__name__}).", file=sys.stderr, flush=True)
        market = None
    if market:
        quotes = live_trial.nhl_quotes(outcomes, *market)
    pick = live_trial.nhl_pick(quotes)
    reason = "выбран исход" if pick else "ни одна цена не прошла фильтры" if quotes else "нет проверенной лайв-линии"
    try:
        live_trial.record(game, observed=observed, model="nhl-poisson-remaining-v1", phase=str(period),
                          clock=clock, score=score, minutes=60, quotes=quotes, decision=pick,
                          reason=reason, outcomes=outcomes)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"Журнал лайва недоступен ({type(error).__name__}).", file=sys.stderr, flush=True)

    labels = {"H": f"П1 · {game.home}", "D": "Х · Ничья", "A": f"П2 · {game.away}"}
    lines = [f"<b>{escape(game.title())}</b>",
             f"🔴 {score[0]}:{score[1]} · {period}-й период · осталось {clock // 60}:{clock % 60:02d}",
             "", "<b>Исход 1X2 · основное время</b>"]
    displayed = {quote["market"]: quote for quote in quotes}
    for key, entry in outcomes.items():
        probability = f"{entry['probability']:.1%}".replace(".", ",")
        minimum = entry["minimum_odds"]
        threshold = (f"сигнал от {minimum:.2f}".replace(".", ",") if minimum is not None
                     else f"ниже {MIN_RECOMMENDED_PROBABILITY:.0%}")
        parts = [escape(labels[key]), probability, threshold]
        if key in displayed:
            parts.append(f"цена {displayed[key]['odds']:.2f}".replace(".", ","))
        lines.append(" · ".join(parts))
    if pick:
        price = f"{pick['odds']:.2f}".replace(".", ",")
        ev = f"{pick['ev']:+.1%}".replace(".", ",")
        lines.extend(("", f"<b>{escape(labels[pick['market']])} · {price} · EV {ev}</b>"))
    elif quotes:
        lines.extend(("", "Нет подходящей ставки."))
    else:
        lines.extend(("", "Свежая лайв-линия не подтверждена."))
    if quotes:
        stamp = datetime.fromisoformat(quotes[0]["updated_at"]).astimezone(MSK)
        lines.append(f"{escape(quotes[0]['book'])} · обновление {stamp:%H:%M:%S} МСК")
    return "\n".join(lines)


def plain_report(text):
    return unescape(re.sub(r'</?b>|<a href="[^"]+">|</a>|</?blockquote(?: expandable)?>', "", text))


def style_match_report(text):
    """Turn the existing report headings into Telegram quote blocks."""
    header, *sections = re.split(r"\n(?=<b>[^\n]+</b>\n)", text)
    if not sections:
        return text

    blocks = [header.rstrip()]
    for section in sections:
        heading, _, body = section.rstrip().partition("\n")
        quote = ("blockquote expandable" if body.count("\n") >= 2
                 and heading != "<b>🎯 Рекомендованные ставки</b>" else "blockquote")
        blocks.append(f"<{quote}>{heading}\n{body}</blockquote>")
    return "\n\n".join(blocks)


def pick_line(pick):
    probability = f"{pick.probability:.1%}".replace(".", ",")
    return f"{pick.label} · кэф {pick.odds.replace('.', ',')} · вероятность модели {probability}"


def scan_failure(detail, error=None):
    if isinstance(error, subprocess.TimeoutExpired):
        return "Расчёт модели не уложился в отведённое время"
    if isinstance(error, subprocess.CalledProcessError):
        return "Ошибка расчётной модели"
    if code := re.search(r"The Odds API вернул HTTP (\d{3})", detail):
        return f"The Odds API вернул HTTP {code[1]}"
    if "для кубковой модели нужны результаты" in detail.casefold():
        return "Не хватает истории команд для кубковой модели"
    if "Предматчевый прогноз на этот матч недоступен" in detail:
        return "Матч уже успел начаться"
    if "нейтральном поле" in detail:
        return "Кубковая модель пока не поддерживает нейтральное поле"
    if "бесплатный тариф" in detail:
        return "Бесплатный тариф API‑SPORTS не отдаёт расписание на эту дату"
    if "достигнут лимит запросов" in detail:
        return "Достигнут лимит запросов API‑SPORTS"
    if "не сопоставился с расписанием API‑SPORTS" in detail:
        return "Матч не сопоставился с расписанием источника котировок"
    if "не удалось сопоставить команды" in detail.casefold() or "архив" in detail.casefold():
        return "Не хватает данных в архиве команд"
    if "нет доступных котировок" in detail or "нет котировок" in detail:
        return "У источника нет котировок на поддерживаемые рынки"
    if "квоты The Odds API" in detail:
        return "Не хватает квоты The Odds API для запроса котировок"
    if "ключа API" in detail or "переменную окружения" in detail:
        return "Источник котировок требует настройки"
    if "котиров" in detail.casefold() or "API" in detail:
        return "Источник котировок временно не отдал данные"
    return "Не удалось получить прогноз"


class TelegramAPIError(ValueError):
    def __init__(self, method, code):
        super().__init__(f"{method} · код {code}")
        self.code = code


class Bot:
    def __init__(self, token):
        self.token = token
        self.cache = None
        self.recent_reports = {}
        self.statistics_archives = {}
        self.recent_lock = Lock()
        self.assistant_history = {}
        self.assistant_schedules = {}
        self.assistant_jobs = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qwen")
        self.signal_jobs = ThreadPoolExecutor(max_workers=1, thread_name_prefix="daily-signals")
        self.running_scans = set()
        self.scan_lock = Lock()
        self.analysis_cache = AnalysisCache(ROOT / "data" / "analysis-cache.sqlite3")
        self.last_preview_day = None
        self.last_scan = {}
        self.signal_attempts = {}
        # Telegram принимает для иконки кнопки ID пользовательского эмодзи.
        self.icons = json.loads(os.getenv("TELEGRAM_CLUB_EMOJI", "{}"))

    def api(self, method, **data):
        # URL с секретом и тело запроса поступают в curl через stdin.
        body = json.dumps(data, ensure_ascii=True)
        config = f'url = "https://api.telegram.org/bot{self.token}/{method}"\ndata = {json.dumps(body)}\n'
        proc = subprocess.run(["curl", "--disable", "--silent", "--max-time", "45",
                               "--header", "Content-Type: application/json", "--config", "-"],
                              input=config, capture_output=True, text=True, check=True)
        response = json.loads(proc.stdout)
        if not response["ok"]:
            code = response.get("error_code")
            raise TelegramAPIError(method, code)
        return response["result"]

    def receive_image(self, file):
        if file.get("file_size", 0) > bet_receipt.MAX_IMAGE:
            raise ValueError("Размер скриншота должен быть до 8 МБ.")
        remote = self.api("getFile", file_id=file["file_id"])
        path = remote.get("file_path", "")
        if not re.fullmatch(r"[A-Za-z0-9_/-]+\.[A-Za-z0-9]+", path):
            raise OSError("Telegram не вернул путь к изображению")
        config = f'url = "https://api.telegram.org/file/bot{self.token}/{path}"\n'
        result = subprocess.run(
            ["curl", "--disable", "--fail", "--silent", "--max-time", "25",
             "--max-filesize", str(bet_receipt.MAX_IMAGE), "--config", "-"],
            input=config.encode(), capture_output=True, check=True,
        )
        return result.stdout

    def express_confirmation(self, chat, owner, receipt, now):
        legs = []
        for leg in receipt.legs:
            row = bet_receipt.matching_pick_row(chat, owner, leg, now, identify_started=True)
            fixture = dict(row) if row is not None else self.receipt_fixture(chat, owner, leg, now)
            if fixture is None:
                return f"\n\nНе смог однозначно найти матч {leg.home} — {leg.away}. Экспресс ждёт уточнения.", {}
            legs.append({key: fixture[key] for key in ("league", "match_id", "kickoff", "title")}
                        | {"market": leg.market, "odds": format(leg.odds, "f"),
                           "probability": fixture.get("probability")})
        if len({(leg["league"], leg["match_id"]) for leg in legs}) != len(legs):
            return "\n\nДля журнала нужны исходы из разных матчей.", {}
        below, unknown = [], []
        for leg in legs:
            ev = bet_receipt.coupon_leg_ev(leg["market"], leg["odds"], leg["probability"])
            if ev is None:
                unknown.append(f'{leg["title"]} · {market_label(leg["market"])}')
            elif ev < Decimal(str(DEFAULT_MIN_EV)):
                below.append(f'{leg["title"]} · {market_label(leg["market"])} · EV {ev:+.1%}')
        if below or unknown:
            lines = ["Экспресс не проходит фильтр. Нужен EV от +5% на каждом исходе."]
            if below:
                lines.extend(("Ниже порога", *below))
            if unknown:
                lines.extend(("EV не подтверждён", *unknown))
            assessment = "\n".join(lines)
            if receipt.draft:
                return "\n\n" + assessment + "\nУже поставленный купон можно записать по его скриншоту.", {}
        else:
            assessment = "Все исходы прошли фильтр EV от +5% по коэффициентам купона."
        try:
            ident = bet_trial.remember_express(chat, owner, legs, receipt.odds, receipt.stake, now)
        except ValueError as error:
            return "\n\n" + str(error), {}
        note = ("\n\nЭто экран оформления. Подтверди запись после того, как поставишь экспресс."
                if receipt.draft else "\n\nПодтверди запись уже поставленного экспресса.")
        action = "express" if receipt.draft else "receipt_express"
        note += "\n" + assessment + "\nКаждый учтённый исход появится отдельной строкой."
        return note, {"reply_markup": {"inline_keyboard": [[
            {"text": "Я поставил экспресс", "callback_data": f"{action}:{ident}"}
        ]]}}

    def receipt_fixture(self, chat, owner, receipt, now):
        known = bet_receipt.known_fixtures(chat, owner, receipt, now)
        if known:
            return next(iter(known.values())) if len(known) == 1 else None
        kickoff = bet_receipt.receipt_kickoff(receipt.kickoff, now)
        if kickoff is None:
            return None
        sports = {"хоккей": ("nhl", "khl"), "футбол": ("football",)}.get(
            receipt.sport, ("nhl", "khl", "football"))
        day = kickoff.date()
        searches = [(day, sport) for sport in sports]
        if "nhl" in sports and kickoff.hour < nhl.MORNING_CUTOFF:
            searches.append((day - timedelta(days=1), "nhl"))
        with ThreadPoolExecutor(max_workers=len(searches)) as pool:
            jobs = [(date, pool.submit(self.games, date, sport)) for date, sport in searches]
            matches = {}
            for date, future in jobs:
                games, _ = future.result()
                for game in games:
                    if bet_receipt.fixture_matches(receipt, game.title(), game.league, game.start, now,
                                                   identify_started=True):
                        matches[game.league, game.id] = dict(league=game.league, match_id=game.id,
                                                           kickoff=game.start.isoformat(), title=game.title())
        return next(iter(matches.values())) if len(matches) == 1 else None

    def receipt_confirmation(self, chat, owner, receipt, now):
        markup = {}
        if not bet_trial.START <= now.date() <= bet_trial.END:
            return "\n\nПериод записи в тест закрыт.", markup
        if isinstance(receipt, bet_receipt.Express):
            return self.express_confirmation(chat, owner, receipt, now)
        matching = bet_receipt.matching_pick_row(chat, owner, receipt, now, identify_started=True)
        if matching is None:
            fixture = self.receipt_fixture(chat, owner, receipt, now)
            if fixture is None:
                return "\n\nНе смог однозначно найти матч. Пришли купон с командами и временем начала.", markup
            game = Match(fixture["league"], fixture["match_id"], datetime.fromisoformat(fixture["kickoff"]),
                         receipt.home, receipt.away, "")
            pick = bet_trial.Pick(receipt.market, market_label(receipt.market),
                                 format(receipt.odds, "f"), bet_trial.RECEIPT_ONLY)
            ident = bet_trial.remember(chat, owner, game, pick, now, from_receipt=True)
            matching = dict(fixture, id=ident, placed=None, probability=bet_trial.RECEIPT_ONLY)
        if matching is not None:
            if matching["placed"]:
                return "\n\nУже в журнале теста.", markup
            odds = format(receipt.odds.normalize(), "f")
            amount = format(receipt.stake.normalize(), "f")
            callback = f"receipt:{matching['id']}:{odds}:{amount}"
            if len(callback) <= 64:
                label = f"Подтвердить: {receipt.home} — {receipt.away}"
                markup["reply_markup"] = {"inline_keyboard": [[{"text": label, "callback_data": callback}]]}
                ev = bet_receipt.coupon_leg_ev(receipt.market, receipt.odds, matching["probability"])
                if ev is not None and ev < Decimal(str(DEFAULT_MIN_EV)):
                    return (f"\n\nПри коэффициенте из купона ожидаемая доходность {ev:+.1%}, "
                            f"ниже порога модели {DEFAULT_MIN_EV:+.0%}.", markup)
                return "", markup
            return "\n\nДля записи используй команду /stake из прогноза.", markup

    def send_receipt(self, chat, owner, file, now):
        blocks, buttons = [], []

        def verify_fixture(receipt):
            try:
                return self.receipt_fixture(chat, owner, receipt, now) is not None
            except (OSError, KeyError, ValueError, sqlite3.Error, subprocess.SubprocessError):
                return False

        try:
            receipts, errors = bet_receipt.read_receipts(self.receive_image(file), verify_fixture=verify_fixture)
        except ValueError as error:
            blocks.append(str(error) if type(error) is ValueError else "Не удалось прочитать скриншот.")
        except (OSError, KeyError, subprocess.SubprocessError):
            blocks.append("Не удалось обработать фото. Попробуй прислать скриншот в JPEG или PNG.")
        else:
            for receipt in receipts:
                try:
                    note, markup = self.receipt_confirmation(chat, owner, receipt, now)
                except (OSError, KeyError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                    print(f"Ошибка сверки купона ({type(error).__name__}).", file=sys.stderr, flush=True)
                    note, markup = "\n\nКупон прочитан. Сверка с журналом временно недоступна.", {}
                blocks.append(receipt.summary() + note)
                buttons.extend(markup.get("reply_markup", {}).get("inline_keyboard", []))
            blocks.extend(errors)
        text = "\n\n──────────\n\n".join(blocks)
        if len(text) <= 3900:
            data = {"reply_markup": {"inline_keyboard": buttons}} if buttons else {}
            self.api("sendMessage", chat_id=chat, text=text, **data)
        else:
            for i in range(0, len(text), 3900):
                data = {"reply_markup": {"inline_keyboard": buttons}} if buttons and i + 3900 >= len(text) else {}
                self.api("sendMessage", chat_id=chat, text=text[i:i + 3900], **data)

    def remember_statistics_archive(self, chat, owner, pages):
        key = secrets.token_hex(5)
        with self.recent_lock:
            if len(self.statistics_archives) >= 64:
                self.statistics_archives.pop(next(iter(self.statistics_archives)))
            self.statistics_archives[key] = (chat, owner, pages)
        return key

    def send_statistics_archive(self, chat, owner, now, *, section="history", key=None, page=0):
        if key is None:
            view = bet_trial.statistics_view(chat, owner, now)
            sections = {"history": view.history_pages(), "details": view.details_pages()}
            key = self.remember_statistics_archive(chat, owner, sections)
        else:
            with self.recent_lock:
                archive = self.statistics_archives.get(key)
            if archive is None or archive[:2] != (chat, owner):
                self.api("sendMessage", chat_id=chat, text="Открой «Статистику теста» заново, чтобы обновить отчёт.")
                return
            sections = archive[2]
        pages = sections[section]
        if page >= len(pages):
            self.api("sendMessage", chat_id=chat, text="Дальше страниц нет.")
            return
        markup = {}
        if page + 1 < len(pages):
            markup = {"reply_markup": {"inline_keyboard": [[
                {"text": "Ещё", "callback_data": f"stats:{section}:{key}:{page + 1}"}
            ]]}}
        title = "История" if section == "history" else "Итоги и разборы"
        self.api("sendMessage", chat_id=chat, text=f"<b>{title} · {page + 1}/{len(pages)}</b>\n{pages[page]}",
                 parse_mode="HTML", **markup)

    def send_statistics(self, chat, owner, now, *, view=None):
        names = {code: name for code, (_, name) in LEAGUES.items()}
        names.update(nhl="НХЛ", khl="КХЛ", nba="НБА")
        view = view if view is not None else bet_trial.statistics_view(chat, owner, now, league_names=names)
        sections = {"history": view.history_pages(), "details": view.details_pages()}
        key = self.remember_statistics_archive(chat, owner, sections)
        buttons = [{"text": title, "callback_data": f"stats:{section}:{key}:0"}
                   for section, title in (("history", "История"), ("details", "Итоги и разборы"))
                   if sections[section]]
        markup = {"reply_markup": {"inline_keyboard": [buttons]}} if buttons else {}
        pages = view.rich_messages()
        if pages:
            try:
                self.api("sendRichMessage", chat_id=chat, rich_message={"blocks": pages[0]})
            except TelegramAPIError as error:
                if error.code not in {400, 404, 501}:
                    raise
            else:
                for page in pages[1:]:
                    self.api("sendRichMessage", chat_id=chat, rich_message={"blocks": page})
                self.api("sendMessage", chat_id=chat, text=view.summary_message(), parse_mode="HTML", **markup)
                return
        messages = view.plain_messages()
        for message in messages[:-1]:
            self.api("sendMessage", chat_id=chat, text=message, parse_mode="HTML")
        self.api("sendMessage", chat_id=chat, text=messages[-1], parse_mode="HTML", **markup)

    def remember_report(self, chat, owner, game, text, pick, now):
        with self.recent_lock:
            recent = self.recent_reports.setdefault((chat, owner), {})
            key = game.league, game.id
            recent.pop(key, None)
            recent[key] = game, text, pick, now
            if len(recent) > 8:
                del recent[next(iter(recent))]

    def saved_forecast(self, game):
        football = game.league in LEAGUES

        def compute():
            forecast = football_forecast(game) if football else OTHER_LEAGUES[game.league].forecast(game)
            now = datetime.now(MSK)
            if "error" not in forecast:
                if football:
                    forecast["news"] = football_news(game, now)
                forecast["calculated_at"] = now.isoformat()
            return forecast

        kind = {"nba": "nba-stats-v1", "nhl": "nhl-stats-v5", "khl": "khl-stats-v2",
                "ucl": "ucl-stats-domestic-v4", "uel": "uel-stats-domestic-v1",
                "uecl": "uecl-stats-domestic-v1"}.get(
            game.league, "cup-stats-v2" if game.league in DOMESTIC_CUPS else "football-stats-corners-v4")
        return self.analysis_cache.get(game, kind, compute,
                                       ttl=lambda value: 600 if "error" in value else 1800 if game.league == "nba" else 16 * 3600)

    def game_analysis(self, game, *, full=True, markets=False):
        if not game.available():
            return "Предматчевый прогноз на этот матч недоступен.", None, None
        if game.league in LEAGUES and game.start > datetime.now(MSK) + timedelta(hours=48):
            return "Футбольный прогноз появится за 48 часов до начала матча.", None, None
        squads = None
        if game.league in UEFA_CLUB_LEAGUES:
            squads = self.analysis_cache.get(game, "uefa-squads-v3",
                                            lambda: ucl_lineups.match_context(game), ttl=300)
        forecast = self.saved_forecast(game)
        if "error" in forecast:
            return forecast["error"], None, None
        if game.league in LEAGUES:
            prefix = {"ucl": "ucl-quotes-squads-v1", "uel": "uel-quotes-domestic-v2",
                      "uecl": "uecl-quotes-domestic-v1"}.get(
                game.league, "cup-quotes-v2" if game.league in DOMESTIC_CUPS
                else "football-quotes-espn-and-expanded-v3")
            prefix += "-all-lines-v2"
            if squads is not None and game.league == "ucl":
                day = game.start.astimezone(ZoneInfo("Europe/Zurich")).date()
                total = ucl_squad_model.adjusted_total(day, forecast["rates"], squads)
                if total is not None:
                    forecast = dict(forecast, squad_total=total)
                    signature = json.dumps(total, sort_keys=True).encode()
                    prefix += "-" + hashlib.sha256(signature).hexdigest()[:12]
            priced = self.analysis_cache.get(game, f"{prefix}-full")
            if priced is None:
                kind = f"{prefix}-full" if full else f"{prefix}-main"
                def compute_prices():
                    return football_prices(game, forecast, full,
                                           save_outcomes=self.analysis_cache.save_epl_outcomes)

                priced = self.analysis_cache.get(game, kind, compute_prices,
                                                 ttl=lambda value: 600 if value["incomplete"] else 1800)
            if not game.available():
                return "Предматчевый прогноз на этот матч недоступен.", None, None
            if markets:
                return format_football_markets(game, priced["market_groups"], priced["notices"]), None, None
            rows = priced["candidates"]
            candidates = (sorted((bet_trial.Pick(**row) for row in rows),
                                 key=lambda row: pick_priority(row.probability, row.odds), reverse=True)
                          if rows is not None else None)
            pick = candidates[0] if candidates else None
            return (format_report(game, forecast, pick, priced["notices"], priced["available"],
                                  mixed_outcomes=priced.get("mixed_outcomes"), candidates=candidates,
                                  squads=squads), pick, candidates)

        def compute_sports_report():
            picks, rows = [], []
            report = nba.report if game.league == "nba" else hockey_report
            text = report(game, forecast, on_pick=picks.append, on_candidates=rows.append)
            return {"text": text, "pick": vars(picks[0]) if picks else None,
                    "candidates": [vars(pick) for pick in rows[0]] if rows else None}

        kind = {"nba": "nba-priced-v3", "nhl": "nhl-priced-v6", "khl": "hockey-v4"}[game.league]
        saved = self.analysis_cache.get(game, kind, compute_sports_report,
                                       ttl=lambda value: 600 if value["candidates"] is None else 1800)
        if not game.available():
            return "Предматчевый прогноз на этот матч недоступен.", None, None
        pick = bet_trial.Pick(**saved["pick"]) if saved["pick"] else None
        candidates = ([bet_trial.Pick(**row) for row in saved["candidates"]]
                      if saved["candidates"] is not None else None)
        return saved["text"], pick, candidates

    def prepare_daily_reports(self, now, stopped):
        day = now.date()
        if now.hour < PREVIEW_HOUR or self.last_preview_day == day:
            return
        with ThreadPoolExecutor(max_workers=len(SPORTS)) as pool:
            calendars = list(pool.map(lambda sport: self.games(day, sport), SPORTS))
        games = [game for fixtures, _ in calendars for game in fixtures]
        missing = any(failures for _, failures in calendars)

        def prepare(game):
            try:
                if not stopped.is_set() and game.available():
                    self.saved_forecast(game)
                return True
            except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as error:
                print(f"Предрасчёт {game.league}/{game.id} ({type(error).__name__}).",
                      file=sys.stderr, flush=True)
                return False

        with ThreadPoolExecutor(max_workers=3) as pool:
            completed = all(list(pool.map(prepare, games)))
        if completed and not missing and not stopped.is_set():
            self.last_preview_day = day

    def queue_assistant(self, task, *args):
        def run():
            try:
                task(*args)
            except (OSError, ValueError, KeyError, TypeError, IndexError, sqlite3.Error,
                    subprocess.SubprocessError) as error:
                print(f"Ошибка ответа помощника ({type(error).__name__}).", file=sys.stderr, flush=True)
                try:
                    self.api("sendMessage", chat_id=args[0], text="Не удалось получить данные для ответа. Попробуй ещё раз.")
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass

        self.assistant_jobs.submit(run)

    def send_live_report(self, chat, game, match_data):
        text = build_nhl_live_report(game) if game.league == "nhl" else build_live_report(game)
        markup = {}
        if game.status in football_live.ACTIVE:
            markup["reply_markup"] = {"inline_keyboard": [[
                {"text": "Обновить лайв", "callback_data": f"live:{match_data}"}
            ]]}
        self.api("sendMessage", chat_id=chat, text=text, parse_mode="HTML", **markup)

    def send_match_report(self, chat, text, **markup):
        # Split raw lines before adding blockquotes so every message has balanced HTML.
        pages, lines, size = [], [], 0
        for line in text.split("\n"):
            length = len(line.encode("utf-16-le")) // 2 + 1
            if lines and size + length > 3500:
                pages.append("\n".join(lines))
                lines, size = [], 0
            lines.append(line)
            size += length
        pages.append("\n".join(lines))
        for page in pages[:-1]:
            self.api("sendMessage", chat_id=chat, text=style_match_report(page), parse_mode="HTML")
        self.api("sendMessage", chat_id=chat, text=style_match_report(pages[-1]),
                 parse_mode="HTML", **markup)

    def short_report(self, chat, game, text, pick):
        question = ("В двух коротких предложениях объясни лучший вариант по фактам из справки. "
                    "Если есть только оценка модели, так и скажи. Не повторяй ставку и коэффициент.")
        anchor = f"{game.title()}\n{pick_line(pick)}"
        context = plain_report(text)

        def explain():
            return bot_assistant.ask(question, context)

        digest = hashlib.sha256(f"{anchor}\n{context}".encode()).hexdigest()[:24]
        try:
            explanation = self.analysis_cache.get(game, f"short-{digest}", explain, ttl=1800)
        except (OSError, ValueError, KeyError, TypeError):
            lines = [line for line in context.splitlines()
                     if re.search(r"забивает|пропускает|средний тотал|на недавней выборке", line, re.I)]
            explanation = "\n".join(lines[:2]) or "Полный разбор доступен в карточке матча."
        self.api("sendMessage", chat_id=chat, text=f"{anchor}\n\n{explanation}")

    def upcoming_games(self, day, sports):
        with ThreadPoolExecutor(max_workers=len(sports)) as pool:
            return sorted((game for games, _ in pool.map(lambda sport: self.games(day, sport), sports)
                           for game in games if game.available()), key=lambda game: game.start)

    def ask_assistant(self, chat, owner, question, now):
        key = chat, owner
        history = self.assistant_history.get(key, [])
        with self.recent_lock:
            recent = list(self.recent_reports.get(key, {}).values())
        focus = recent[-1] if recent else None

        def reply(text):
            self.send_scan_lines(chat, text.splitlines())
            self.record_dialogue(key, question, text)

        day = now.date()
        query = question.casefold().replace("ё", "е")
        previous = self.assistant_schedules.get(key)
        if re.search(r"галоч|крестик|отмет\w*.*(?:заш|исход)", query):
            view = bet_trial.statistics_view(chat, owner, now)
            rows = {}
            for row in view.rows:
                fixture = row["league"], row["match_id"]
                rows.setdefault(fixture, []).append(row)
            marks = {"win": "✅", "half_win": "✅½", "loss": "❌", "half_loss": "❌½", "push": "↩️"}
            lines = ["✅ Выигрыш · ❌ Проигрыш · ↩️ Возврат · ⏳ Ждёт расчёта · — Нет исхода в журнале"]
            if previous and previous[3]:
                for game in previous[3]:
                    choices = rows.get((game.league, game.id), [])
                    if not choices:
                        lines.append(f"— {game.start:%d.%m} · {game.title()}")
                    lines.extend(f"{marks.get(row['outcome'], '⏳')} {game.start:%d.%m} · "
                                 f"{game.title()} · {bet_trial.display_market(row)}" for row in choices)
            else:
                lines.extend(f"{marks.get(row['outcome'], '⏳')} {row['title']} · {bet_trial.display_market(row)}"
                             for row in view.rows)
                if not view.rows:
                    lines.append("Журнал пока пуст.")
            reply("\n".join(lines))
            return
        requested = next((sport for word, sport in (
            ("нхл", "nhl"), ("кхл", "khl"), ("нба", "nba"), ("nba", "nba"), ("баскетбол", "nba"),
            ("хокке", "hockey"), ("футбол", "football"))
            if word in query), None)
        any_sport = bool(re.search(r"не обязательн|любой матч|все виды спорта|без разницы", query))
        nearest = bool(re.search(r"ближайш\w+ матч|следующ\w+ матч", query))
        days = tuple(day + timedelta(days=delta) for word, delta in (
            ("позавчера", -2), ("вчера", -1), ("сегодня", 0), ("завтра", 1), ("послезавтра", 2))
                     if re.search(rf"\b{word}\b", query))
        schedule_request = re.search(r"расписани|кто.*(?:играет|на лед)|какие.*матч", query)
        vague_league_day = requested and days and re.search(r"что у нас|что там|а что.*по ", query)
        date_followup = previous and days and re.fullmatch(
            r"(?:а |и )?(?:сегодня|завтра|послезавтра|вчера|позавчера)[?.! ]*", query)
        if nearest or schedule_request or vague_league_day or date_followup or (any_sport and previous):
            sport = "all" if any_sport else requested or (previous[0] if previous else "all")
            nearest = nearest or bool((date_followup or any_sport) and previous and previous[2])
            if not days and any_sport and previous:
                days = previous[1]
            self.answer_schedule(key, sport, days, nearest, now, reply)
            return
        action = None
        if re.search(r"журнал|статистик\w* тест|таблиц\w* став", query):
            action = "statistics"
        if re.search(r"винрейт|\broi\b|окупаемост|прибыл", query):
            action = "summary"
        if re.search(r"(?:проигрышн|проиграл|не зашл|проигрыш).*(?:ставк|прогноз)|"
                     r"(?:ставк|прогноз).*(?:проиграл|не зашл|ошибал)", query):
            action = "losses"
        if re.search(r"ставки в игре|незавершенн\w+ ставк|нерассчитанн\w+ ставк", query):
            action = "active"
        if focus and re.fullmatch(r"(?:а )?(?:что )?(?:по |про )?(?:тотал\w*|фор\w*|"
                                  r"углов\w*|карточк\w*|обе забьют)[?.! ]*", query):
            action = "explain"
        requested_sport = next((sport for word, sport in (
            ("нхл", "nhl"), ("кхл", "khl"), ("нба", "nba"), ("nba", "nba"), ("баскетбол", "nba"),
            ("хокке", "hockey"), ("футбол", "football"))
            if word in query), "all")
        match_request = bool(re.search(r"что скажешь про|что думаешь про|прогноз на|разбор матча", query))
        if action is None and not match_request and re.search(
                r"расписани|кто.*(?:играет|на лед)|какие.*матч", query):
            action = "schedule"
        route = {"action": action, "teams": [], "sport": requested_sport, "day": "", "reply": ""}
        if action is None:
            try:
                route = bot_assistant.route(question, history, day, focus[0].title() if focus else "")
            except (OSError, ValueError, KeyError, TypeError) as error:
                print(f"Маршрутизация Qwen ({type(error).__name__}).", file=sys.stderr, flush=True)
                if match_request:
                    route["action"] = "match"
                else:
                    reply("Qwen сейчас недоступен. Напиши «Покажи журнал», «Какие ставки в игре?» или «Расписание матчей».")
                    return

        action = "match" if route["action"] == "chat" and match_request else route["action"]
        if action in {"statistics", "summary", "losses", "active"}:
            view = bet_trial.statistics_view(chat, owner, now,
                                            league_names={code: name for code, (_, name) in LEAGUES.items()}
                                            | {"nhl": "НХЛ", "khl": "КХЛ", "nba": "НБА"})
            if action == "statistics":
                self.send_statistics(chat, owner, now, view=view)
                self.record_dialogue(key, question, f"{view.report}\nВинрейт {view.rate}\n{view.profit_summary}")
            elif action == "summary":
                reply(f"{view.report}\nВинрейт {view.rate}\n{view.profit_summary}")
            elif action == "active":
                rows, _ = view.groups()
                reply(self.journal_answer(rows, "Ставки в игре", "Ставок в игре нет.", active=True))
            else:
                rows = [row for row in view.rows if row["outcome"] in {"loss", "half_loss"}]
                reply(self.journal_answer(rows, "Проигравшие прогнозы и ставки", "Проигрышей в журнале нет."))
            return
        if action == "signals":
            self.queue_signal_scan(chat, now, question)
            return
        if action in {"signal_status", "bank"}:
            reply(bot_assistant.command(chat, ["/bank" if action == "bank" else "/signals"]))
            return
        if action == "chat":
            reply(route["reply"].strip()[:1400] or "Уточни, какой матч или какую статистику показать.")
            return
        if action == "explain" and focus and not route["day"] and all(
                any(self.assistant_team_matches(team, candidate) for candidate in (focus[0].home, focus[0].away))
                for team in route["teams"]):
            reply(self.explain_report(question, focus[1], history))
            return

        relative = next((delta for word, delta in (
            ("послезавтра", 2), ("позавчера", -2), ("завтра", 1), ("вчера", -1), ("сегодня", 0))
            if re.search(rf"\b{word}\b", query)), None)
        if relative is not None:
            route["day"] = (day + timedelta(days=relative)).isoformat()
        explicit_day = bool(route["day"])
        if explicit_day:
            try:
                day = date.fromisoformat(route["day"])
            except ValueError:
                reply("Уточни дату матча, например «3 декабря».")
                return
        sport = route["sport"]
        sports = {"all": tuple(SPORTS), "hockey": tuple(HOCKEY)}.get(sport, (sport,))
        search_question = action == "match" and match_request and not route["teams"]
        if action != "schedule" and not route["teams"] and not search_question:
            if focus and not explicit_day:
                self.answer_match(chat, owner, question, action, focus[0], now, history, reply)
            else:
                reply("Укажи название команды или обе команды, чтобы я нашёл матч.")
            return
        dates = [day]
        if not explicit_day and action != "schedule":
            dates.append(day + timedelta(days=-1 if action == "result" else 1))
        games, missing = {}, set()
        jobs = [(date_value, sport) for date_value in dates for sport in sports]
        with ThreadPoolExecutor(max_workers=min(6, len(jobs))) as pool:
            for fixtures, failures in pool.map(lambda job: self.games(*job), jobs):
                games.update({(game.league, game.id): game for game in fixtures})
                missing.update(failures)
        matches = sorted((game for game in games.values() if all(
            any(self.assistant_team_matches(team, candidate) for candidate in (game.home, game.away))
            for team in route["teams"])), key=lambda game: game.start)
        if search_question:
            matches = [game for game in matches if any(
                self.assistant_team_matches(word, team)
                for word in re.findall(r"[а-яa-z]{3,}", query)
                if word not in {"что", "думаешь", "скажешь", "прогноз", "матч", "матча", "разбор"}
                for team in (game.home, game.away))]
        if action == "schedule":
            self.show_schedule(key, sport, (day,), False, matches, missing, reply)
            return
        if not explicit_day:
            if action == "result":
                matches = [game for game in matches if game.start <= now]
            else:
                matches = [game for game in matches if game.available()]
        if len(matches) == 1:
            self.answer_match(chat, owner, question, action, matches[0], now, history, reply)
        elif matches:
            reply("Нашлось несколько матчей. Уточни пару или дату.\n" +
                  "\n".join(f"{game.start:%d.%m} · {game.title()}" for game in matches[:8]))
        else:
            reply("Матч не найден в доступном расписании. Уточни названия команд или дату.")

    def answer_schedule(self, key, sport, days, nearest, now, reply):
        sports = {"all": tuple(SPORTS), "hockey": tuple(HOCKEY)}.get(sport, (sport,))
        search_days = days or tuple(now.date() + timedelta(days=i) for i in range(3 if nearest else 1))
        fixtures, missing = {}, set()
        jobs = [(day, selected) for day in search_days for selected in sports]
        with ThreadPoolExecutor(max_workers=min(6, len(jobs))) as pool:
            for matches, failures in pool.map(lambda job: self.games(*job), jobs):
                fixtures.update({(g.league, g.id): g for g in matches})
                missing.update(failures)
        games = sorted(fixtures.values(), key=lambda g: (g.start, g.league, g.id))
        if nearest or all(day >= now.date() for day in search_days):
            games = [g for g in games if g.start > now and g.available()]
        if nearest:
            on_requested_days = [g for g in games if g.start.astimezone(MSK).date() in days]
            if days:
                games = on_requested_days or [g for g in games if g.league == "nhl"]
            games = games[:1]
        self.show_schedule(key, sport, days, nearest, games, missing, reply)

    def show_schedule(self, key, sport, days, nearest, games, missing, reply):
        self.assistant_schedules.pop(key, None)
        self.assistant_schedules[key] = (sport, days, nearest, games)
        if len(self.assistant_schedules) > 128:
            del self.assistant_schedules[next(iter(self.assistant_schedules))]
        lines = ["Ближайший матч · МСК" if nearest else "Расписание · МСК"]
        last_day = None
        for game in games:
            date_msk = game.start.astimezone(MSK).date()
            if date_msk != last_day:
                lines.append(f"\n{date_msk:%d.%m}")
                last_day = date_msk
            league = LEAGUES[game.league][1] if game.league in LEAGUES else SPORTS[game.league]
            lines.append(f"{game.title()} · {league}")
        if not games:
            lines.append("Подходящих матчей в доступном расписании нет.")
        if missing:
            lines.append("Расписание недоступно: " + ", ".join(sorted(missing)) + ".")
        reply("\n".join(lines))

    def record_dialogue(self, key, question, answer):
        turns = self.assistant_history.pop(key, [])
        self.assistant_history[key] = (turns + [
            {"role": "user", "content": question[:500]}, {"role": "assistant", "content": answer[:600]}
        ])[-6:]
        if len(self.assistant_history) > 128:
            del self.assistant_history[next(iter(self.assistant_history))]

    @staticmethod
    def assistant_team_matches(name, candidate):
        def normalize(value):
            return " ".join(re.sub(r"[^\w]+", " ", value.casefold().replace("ё", "е")).split())

        requested = normalize(name)
        return bool(requested) and (
            club_key(name) == club_key(candidate) or khl_team_key(name) == khl_team_key(candidate) or any(
                f" {requested} " in f" {normalize(value)} " for value in (candidate, russian_name(candidate))
            )
        )

    @staticmethod
    def journal_answer(rows, title, empty, *, active=False):
        if not rows:
            return empty
        lines = [title]
        for row in rows:
            name = row["title"].partition(" · ")[2] or row["title"]
            odds = row["odds"].replace(".", ",") if row["odds"] is not None else "—"
            kickoff = datetime.fromisoformat(row["kickoff"]).astimezone(MSK)
            line = f"{kickoff:%d.%m} · {name} · {row['label']} · кэф {odds}"
            if row.get("odds_reference"):
                line += " (из прогноза)"
            if active:
                line += f" · {row['progress']}"
            elif row.get("analysis"):
                line += "\n" + row["analysis"]
            lines.extend(("", line))
        return "\n".join(lines)

    @staticmethod
    def explain_report(question, report, history):
        query = question.casefold().replace("ё", "е")
        for pattern, heading in (
            (r"перв\w* тайм|1[-й ]*тайм", "первый тайм"),
            (r"втор\w* тайм|2[-й ]*тайм", "второй тайм"),
            (r"углов", "угловые"), (r"карточ", "карточки"),
            (r"обе забьют", "обе забьют"), (r"тотал", "тотал"), (r"\bфор", "фора"),
        ):
            if re.search(r"почему|объясни|как рассчиты", query) or not re.search(pattern, query):
                continue
            blocks = re.findall(r"<b>([^<]+)</b>\n(.*?)(?=\n<b>|\Z)", report, re.S)
            for title, body in blocks:
                if heading in title.casefold():
                    return plain_report(f"{title}\n{body.strip()}")
            break
        context = plain_report(report)
        try:
            return bot_assistant.ask(question, context, history)
        except (OSError, ValueError, KeyError, TypeError):
            return context[:3600]

    def answer_match(self, chat, owner, question, action, game, now, history, reply):
        if action == "liga_odds" and game.league != "nba":
            text = self.liga_snapshot(game)
            self.api("sendMessage", chat_id=chat, text=text, parse_mode="HTML")
            self.record_dialogue((chat, owner), question, plain_report(text))
            return
        if action == "result" or not game.available():
            row = {"league": game.league, "match_id": game.id, "kickoff": game.start.isoformat()}
            status, result = bet_trial.match_update(row, now)
            lines = [game.title()]
            if result is None:
                lines.append(f"{status}. Итоговый счёт пока недоступен.")
            else:
                period = "с учётом овертайма" if game.league == "nba" else "в основное время"
                lines.append(f"Счёт {period} {result.home}:{result.away}.")
                for label, value in (("Голов в первом тайме", result.half1), ("Угловых", result.corners),
                                     ("Жёлтых карточек", result.yellow)):
                    if value is not None:
                        lines.append(f"{label} · {value}")
                if result.shots:
                    lines.append(f"Броски в створ · {result.shots[0]}:{result.shots[1]}")
            reply("\n".join(lines))
            return
        text, pick, candidates = self.game_analysis(game)
        if candidates is None and game.available() and game.league != "nba":
            text += "\n\n" + self.liga_snapshot(game)
        actual = datetime.now(MSK)
        if text.startswith("<b>"):
            self.remember_report(chat, owner, game, text, pick, actual)
            if pick:
                bet_trial.remember(chat, owner, game, pick, actual)
        context = plain_report(text)
        if action == "explain" or not text.startswith("<b>"):
            reply(self.explain_report(question, text, history) if action == "explain" else context)
        else:
            self.send_match_report(chat, text)
            self.record_dialogue((chat, owner), question, context)

    def liga_snapshot(self, game):
        if snapshot := self.analysis_cache.get(game, "liga-reference"):
            return snapshot
        if not os.environ.get(odds_search.ENV_KEY):
            return "Резервный поиск «Лиги Ставок» пока ждёт подключение Brave Search API."
        return self.analysis_cache.get(game, "liga-search-v1", lambda: odds_search.search(game), ttl=300)

    def send_scan_lines(self, chat, lines, *, buttons=None):
        messages = [""]
        for line in lines:
            if len(messages[-1]) + len(line) > 3700:
                messages.append(line)
            else:
                messages[-1] += ("\n" if messages[-1] else "") + line
        for index, message in enumerate(messages):
            markup = {"reply_markup": {"inline_keyboard": buttons}} if buttons and index == len(messages) - 1 else {}
            self.api("sendMessage", chat_id=chat, text=message, **markup)

    def send_skipped_signals(self, chat):
        with self.scan_lock:
            previous = self.last_scan.get(chat)
        if previous is None:
            self.api("sendMessage", chat_id=chat,
                     text="Причины старой проверки не сохранились. После нового обзора «Сигналы» здесь появится список матчей.")
            return
        day, skipped, missing = previous
        lines = [f"Пропуски проверки · {day:%d.%m}"]
        if not skipped and not missing:
            lines.append("Все матчи из доступного расписания проверены.")
        for reason, matches in skipped.items():
            lines.extend(("", f"{reason} · {len(matches)}", *(f"• {match}" for match in matches)))
        if missing:
            lines.extend(("", "Расписание недоступно: " + ", ".join(missing) + "."))
        self.send_scan_lines(chat, lines)

    def scan_signals(self, chat, day, sports):
        with ThreadPoolExecutor(max_workers=len(sports)) as pool:
            calendars = list(pool.map(lambda sport: self.games(day, sport), sports))
        fixtures = {(game.league, game.id): game for games, _ in calendars
                    for game in games if game.available()}
        missing = [name for _, failures in calendars for name in failures]
        games = sorted(fixtures.values(), key=lambda game: game.start)
        results = []
        skipped = {}

        def check(game):
            try:
                detail, _, received = self.game_analysis(game, full=False)
            except (OSError, ValueError, KeyError, IndexError, sqlite3.Error, subprocess.SubprocessError) as error:
                return None, scan_failure(str(error), error)
            if received is None:
                return None, scan_failure(detail)
            return bot_assistant.signal_match(received), None

        with ThreadPoolExecutor(max_workers=3) as pool:
            for game, (pick, reason) in zip(games, pool.map(check, games)):
                if reason:
                    date_label = f"{game.start:%d.%m} " if game.start.date() != day else ""
                    skipped.setdefault(reason, []).append(date_label + game.title())
                    continue
                if pick is not None and game.available():
                    results.append((game, pick))

        with self.scan_lock:
            self.last_scan[chat] = day, skipped, missing
        unavailable = sum(map(len, skipped.values()))
        title = f"Сигналы · {day:%d.%m}"
        settings = [{"text": "Настройки сигналов", "callback_data": "signals:settings"}]
        extra = [[{"text": "Какие матчи пропущены", "callback_data": "signals:skipped"}]] if skipped or missing else []
        if not results:
            message = ("Среди проверенных матчей подходящих ставок нет." if len(games) > unavailable
                       else "Нет матчей, по которым удалось проверить сигнал.")
            self.send_scan_lines(chat, [title, message], buttons=[*extra, settings])
            return
        for offset in range(0, len(results), 10):
            lines = [title]
            buttons = []
            for index, (game, pick) in enumerate(results[offset:offset + 10], offset + 1):
                odds = f"{float(pick.odds):.2f}".replace(".", ",")
                stamp = f"{game.start:%d.%m} " if game.start.date() != day else ""
                lines.append(f"{index}. {stamp}{game.title()} · {pick.label} · {odds}")
                buttons.append([{"text": f"{index}. Разбор матча",
                                 "callback_data": f"{game.start.date()}/{game.league}/{game.id}"}])
            if offset + 10 >= len(results):
                buttons.extend([*extra, settings])
            self.send_scan_lines(chat, lines, buttons=buttons)

    def queue_signal_scan(self, chat, now, question=""):
        day = now.date() + timedelta(days="завтра" in question.casefold())
        sports = [sport for marker, sport in (("нхл", "nhl"), ("кхл", "khl"), ("футбол", "football"),
                                              ("нба", "nba"), ("nba", "nba"), ("баскетбол", "nba"))
                  if marker in question.casefold()] or list(SPORTS)
        with self.scan_lock:
            running = chat in self.running_scans
            if not running:
                self.running_scans.add(chat)
        if running:
            self.api("sendMessage", chat_id=chat, text="Проверка матчей уже идёт.")
            return

        def run():
            try:
                self.scan_signals(chat, day, sports)
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                print(f"Ошибка обзора сигналов ({type(error).__name__}).", file=sys.stderr, flush=True)
                self.api("sendMessage", chat_id=chat, text="Не удалось завершить обзор сигналов. Попробуй позже.")
            finally:
                with self.scan_lock:
                    self.running_scans.discard(chat)

        try:
            self.api("sendMessage", chat_id=chat, text=f"Проверяю предстоящие матчи на {day:%d.%m} по МСК.")
            self.signal_jobs.submit(run)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            with self.scan_lock:
                self.running_scans.discard(chat)
            raise

    def send_signal_settings(self, chat):
        text = bot_assistant.command(chat, ["/signals"])
        enabled = bot_assistant.live_subscription(chat)
        text += ("\n\nЛайв-сигналы ЛЧ, ЛЕ и ЛК " + ("включены." if enabled else "выключены.")
                 + " Порог 70%, кэф от 1,60. Источник котировок — Фонбет.")
        live_button = {"text": "Выключить лайв ЛЧ, ЛЕ и ЛК" if enabled else "Включить лайв ЛЧ, ЛЕ и ЛК",
                       "callback_data": "signals:live-off" if enabled else "signals:live-on"}
        self.api("sendMessage", chat_id=chat, text=text, reply_markup={"inline_keyboard": [[
            {"text": "Включить", "callback_data": "signals:on"},
            {"text": "Выключить", "callback_data": "signals:off"},
        ], [{"text": "Проверить матчи сегодня", "callback_data": "signals:today"}], [live_button]]})

    def live_signal_cycle(self, now, stopped):
        if not bot_assistant.live_recipients():
            return

        @lru_cache(maxsize=1)
        def source():
            try:
                return fonbet_odds.live_snapshot()
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"Лайв-линия Фонбета недоступна ({type(error).__name__}).",
                      file=sys.stderr, flush=True)
                return None

        days = [now.date()]
        if now.hour < 3:
            days.append(now.date() - timedelta(days=1))
        fixtures = []
        for day in days:
            for league in UEFA_CLUB_LEAGUES:
                try:
                    fixtures.extend(schedule(league, day))
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        for game in fixtures:
            day = game.start.date()
            if stopped.is_set():
                return
            if game.status not in football_live.ACTIVE:
                continue
            chats = bot_assistant.live_recipients(game)
            if not chats:
                continue
            try:
                text, advice = analyse_live(game, signal_source=source)
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                continue
            if not advice:
                continue
            button = {"text": "Обновить лайв-разбор",
                      "callback_data": f"live:{day}/{game.league}/{game.id}"}
            for chat in chats:
                if stopped.is_set() or (datetime.now(MSK) - advice[2]).total_seconds() > football_live.MAX_QUOTE_AGE:
                    break
                if bot_assistant.claim_live_signal(chat, game):
                    try:
                        self.api("sendMessage", chat_id=chat, text=f"<b>Лайв-сигнал · {LEAGUES[game.league][1]}</b>\n" + text,
                                 parse_mode="HTML", reply_markup={"inline_keyboard": [[button]]})
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        print(f"Ошибка отправки лайв-сигнала ({type(error).__name__}).",
                              file=sys.stderr, flush=True)

    def signal_cycle(self, now, stopped):
        recipients = bot_assistant.signal_recipients()
        if not recipients:
            return
        day = now.date()
        fixtures = [game for game in self.upcoming_games(day, tuple(SPORTS))
                    if now + timedelta(minutes=10) <= game.start <= now + timedelta(minutes=90)]
        self.signal_attempts = {key: when for key, when in self.signal_attempts.items()
                                if now - when < timedelta(minutes=30)}
        candidates = [game for game in fixtures if (game.league, game.id) not in self.signal_attempts][:4]
        eligible = []
        for game in candidates:
            if stopped.is_set():
                return
            self.signal_attempts[game.league, game.id] = now
            try:
                text, _, rows = self.game_analysis(game, full=False)
            except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError):
                continue
            pick = bot_assistant.signal_match(rows or [])
            if pick:
                eligible.append((game, text, pick))
        eligible.sort(key=lambda candidate: (candidate[2].expected_value, candidate[2].probability),
                      reverse=True)
        for game, text, pick in eligible:
            if stopped.is_set():
                return
            if not game.available():
                continue
            sent_at = datetime.now(MSK)
            for recipient in recipients:
                chat = recipient["chat"]
                if not bot_assistant.claim_signal(chat, sent_at, game):
                    continue
                try:
                    self.remember_report(chat, chat, game, text, pick, sent_at)
                    bet_trial.remember(chat, chat, game, pick, sent_at)
                    edge = f"{pick.expected_value:+.1%}".replace(".", ",")
                    message = f"Сигнал модели\n{game.title()}\n{pick_line(pick)}\nОжидаемая доходность {edge}"
                    if recipient["bank"] and recipient["portion"]:
                        amount = bot_assistant.suggested_stake(recipient["bank"], recipient["portion"])
                        if amount is not None:
                            message += f"\nСумма по твоей доле банка {bot_assistant.rubles(amount)} ₽"
                    button = {"text": "Открыть прогноз", "callback_data": f"{day}/{game.league}/{game.id}"}
                    self.api("sendMessage", chat_id=chat, text=message, reply_markup={"inline_keyboard": [[button]]})
                except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                    print(f"Ошибка отправки сигнала ({type(error).__name__}).", file=sys.stderr, flush=True)

    def football_games(self, day):
        if self.cache and self.cache[0] == day and time.monotonic() < self.cache[1]:
            return self.cache[2:]
        games, missing = [], []
        with ThreadPoolExecutor(max_workers=len(LEAGUES)) as pool:
            jobs = {league: pool.submit(schedule, league, day) for league in LEAGUES}
            for league, future in jobs.items():
                try:
                    games.extend(future.result())
                except (OSError, ValueError, KeyError, IndexError):
                    missing.append(LEAGUES[league][1])
        self.cache = day, time.monotonic() + (20 if missing else 90), games, missing
        return games, missing

    def games(self, day, sport):
        if sport == "football":
            return self.football_games(day)
        try:
            return OTHER_LEAGUES[sport].schedule(day), []
        except (OSError, ValueError, KeyError):
            return [], [SPORTS[sport].split(" ", 1)[1]]

    def send_calendar(self, chat, selected, today):
        monday = selected - timedelta(days=selected.weekday())
        rows = []
        for offset, weekday in enumerate(WEEKDAYS):
            day = monday + timedelta(days=offset)
            label = f"{weekday} · {day:%d.%m}" + (" · сегодня" if day == today else "")
            rows.append([{"text": label, "callback_data": f"day:{day}"}])
        rows.append([
            {"text": "‹ Неделя", "callback_data": f"calendar:{monday - timedelta(days=7)}"},
            {"text": "Сегодня", "callback_data": f"day:{today}"},
            {"text": "Неделя ›", "callback_data": f"calendar:{monday + timedelta(days=7)}"},
        ])
        self.api("sendMessage", chat_id=chat, text="Выберите дату по Москве.",
                 reply_markup={"inline_keyboard": rows})

    def send_sports(self, chat, day):
        rows = [
            [
                {"text": SPORTS["football"], "callback_data": f"sport:football:{day}"},
                {"text": "🏒 Хоккей", "callback_data": f"sport:hockey:{day}"},
            ],
            [{"text": SPORTS["nba"], "callback_data": f"sport:nba:{day}"}],
            [{"text": "‹ Даты", "callback_data": f"calendar:{day}"}],
        ]
        self.api("sendMessage", chat_id=chat, text=f"Выберите дисциплину · {day:%d.%m.%Y}",
                 reply_markup={"inline_keyboard": rows})

    def send_hockey_leagues(self, chat, day):
        rows, missing = [], []
        with ThreadPoolExecutor(max_workers=len(HOCKEY)) as pool:
            jobs = {league: pool.submit(self.games, day, league) for league in HOCKEY}
            for league, job in jobs.items():
                games, unavailable = job.result()
                missing.extend(unavailable)
                label = SPORTS[league] + (f" · {len(games)}" if games else "")
                rows.append([{"text": label, "callback_data": f"sport:{league}:{day}"}])
        rows.append([{"text": "‹ Дисциплины", "callback_data": f"day:{day}"}])
        title = f"Выберите хоккейную лигу · {day:%d.%m.%Y}"
        if missing:
            title += "\nРасписание недоступно: " + ", ".join(missing)
        self.api("sendMessage", chat_id=chat, text=title,
                 reply_markup={"inline_keyboard": rows})

    def send_football_groups(self, chat, day):
        games, missing = self.football_games(day)
        counts = Counter(game.league for game in games)
        rows = []
        for code, (name, leagues) in FOOTBALL_GROUPS.items():
            count = sum(counts[league] for league in leagues)
            incomplete = any(LEAGUES[league][1] in missing for league in leagues)
            label = (f"≥{count}" if count else "…") if incomplete else str(count)
            rows.append([{"text": f"{name} · {label}", "callback_data": f"country:{day}:{code}"}])
        rows.append([{"text": "‹ Дисциплины", "callback_data": f"day:{day}"}])
        title = f"⚽ Выберите страну или еврокубки · {day:%d.%m.%Y}"
        if missing:
            title += "\nРасписание недоступно: " + ", ".join(missing)
        self.api("sendMessage", chat_id=chat, text=title,
                 reply_markup={"inline_keyboard": rows})

    def send_leagues(self, chat, day, group):
        name, leagues = FOOTBALL_GROUPS[group]
        games, missing = self.football_games(day)
        counts = Counter(game.league for game in games)
        rows = []
        for league in leagues:
            label = LEAGUES[league][1]
            count = "…" if label in missing else counts[league]
            rows.append([{"text": f"{label} · {count}", "callback_data": f"league:{day}:{league}"}])
        rows.append([{"text": "‹ Страны и еврокубки", "callback_data": f"sport:football:{day}"}])
        title = f"⚽ {name} · {day:%d.%m.%Y}"
        self.api("sendMessage", chat_id=chat, text=title,
                 reply_markup={"inline_keyboard": rows})

    def send_games(self, chat, day, sport, *, league=None):
        games, missing = self.games(day, sport)
        name = SPORTS[sport]
        if league is not None:
            name = LEAGUES[league][1]
            games = [game for game in games if game.league == league]
            missing = [name] if name in missing else []
        rows = []
        for game in sorted(games, key=lambda item: item.start):
            label = game.title()
            if sport in {"nhl", "nba"} and game.start.date() > day:
                next_day = "Завтра" if day == datetime.now(MSK).date() else f"{game.start:%d.%m}"
                label = f"{next_day} · {label}"
            if game.league in (*LEAGUES, "nhl") and game.status in football_live.ACTIVE:
                label += " · LIVE"
            elif not game.available():
                label += " · " + {
                    "STATUS_FIRST_HALF": "идёт", "STATUS_SECOND_HALF": "идёт",
                    "STATUS_HALFTIME": "перерыв", "STATUS_IN_PROGRESS": "идёт",
                    "STATUS_FULL_TIME": "завершён", "STATUS_FINAL": "завершён",
                    "STATUS_POSTPONED": "перенесён",
                }.get(game.status, "предматчевый прогноз закрыт")
            button = {"text": label, "callback_data": f"{day}/{game.league}/{game.id}"}
            icon = self.icons.get(russian_name(game.home))
            if not icon and sport in HOCKEY_EMOJI:
                icons = HOCKEY_EMOJI[sport]
                names = (game.home, game.away)
                if sport == "khl":
                    names = tuple(map(khl_team_key, names))
                icon = next((icons[name] for name in names if name in icons), None)
            if icon:
                button["icon_custom_emoji_id"] = str(icon)
            rows.append([button])
        title = f"{name} · {day:%d.%m.%Y} · время московское"
        if sport == "nhl":
            title += ("\nБлижайшие ночные матчи и следующий игровой вечер"
                      if any(game.start.date() == day and game.start.hour < nhl.MORNING_CUTOFF for game in games)
                      else "\nВечер и следующая ночь")
        if not rows:
            title += "\nВ доступном расписании матчей нет." if missing else "\nНа эту дату матчей нет."
        if missing:
            title += "\nРасписание недоступно: " + ", ".join(missing)
        back = f"country:{day}:{FOOTBALL_GROUP_BY_LEAGUE[league]}" if league else f"sport:hockey:{day}"
        if sport == "nba":
            rows.append([{"text": "‹ Дисциплины", "callback_data": f"day:{day}"}])
        else:
            rows.append([{"text": "‹ Турниры", "callback_data": back}])
        try:
            self.api("sendMessage", chat_id=chat, text=title,
                     reply_markup={"inline_keyboard": rows})
        except TelegramAPIError as error:
            if sport not in HOCKEY_EMOJI or error.code != 400 or not any(
                "icon_custom_emoji_id" in row[0] for row in rows
            ):
                raise
            # Telegram может ограничивать пользовательские эмодзи владельцам ботов.
            for row in rows:
                row[0].pop("icon_custom_emoji_id", None)
            self.api("sendMessage", chat_id=chat, text=title,
                     reply_markup={"inline_keyboard": rows})

    def handle(self, update):
        cb = update.get("callback_query")
        msg = cb.get("message", {}) if cb else update.get("message", {})
        if not msg.get("chat"):
            return
        chat = msg["chat"]["id"]
        sender = (cb or msg).get("from", {}).get("id", chat)
        now = datetime.now(MSK)
        day = now.date()
        if cb:
            try:
                self.api("answerCallbackQuery", callback_query_id=cb["id"])
            except TelegramAPIError as error:
                if error.code != 400:
                    raise
                # Telegram can expire a callback while another update is being processed.

            data = cb.get("data", "")
            action, _, value = data.partition(":")
            if action == "stats":
                if msg["chat"].get("type") == "private" and sender == chat:
                    if value == "history":
                        self.send_statistics_archive(chat, sender, now)
                    elif match := re.fullmatch(r"(history|details):([a-f0-9]{10}):([0-9]{1,6})", value):
                        self.send_statistics_archive(chat, sender, now, section=match[1], key=match[2],
                                                     page=int(match[3]))
                return
            if action == "signals" and value in {"on", "off", "today", "skipped", "settings", "live-on", "live-off"}:
                if msg["chat"].get("type") == "private" and sender == chat:
                    if value == "today":
                        self.queue_signal_scan(chat, now)
                    elif value == "skipped":
                        self.send_skipped_signals(chat)
                    elif value == "settings":
                        self.send_signal_settings(chat)
                    elif value in {"live-on", "live-off"}:
                        bot_assistant.live_subscription(chat, value == "live-on")
                        self.send_signal_settings(chat)
                    else:
                        text = bot_assistant.command(chat, ["/signals", value])
                        self.api("sendMessage", chat_id=chat, text=text)
                return
            if action in {"express", "receipt_express"}:
                if re.fullmatch(r"[0-9]{1,19}", value) and int(value) <= bet_trial.SQLITE_MAX:
                    text = bet_trial.confirm_express(chat, sender, int(value), now,
                                                     from_receipt=action == "receipt_express")
                    self.api("sendMessage", chat_id=chat, text=text)
                return
            if action == "receipt":
                match = re.fullmatch(r"([0-9]{1,19}):([0-9]{1,6}(?:\.[0-9]{1,3})?):([0-9]{1,17}(?:\.[0-9]{1,2})?)", value)
                if match and int(match[1]) <= bet_trial.SQLITE_MAX:
                    text = bet_trial.confirm(chat, sender, int(match[1]), now, match[2], amount=match[3],
                                             from_receipt=True)
                else:
                    text = "Пришли купон заново, чтобы бот смог записать фактическую сумму."
                self.api("sendMessage", chat_id=chat, text=text)
                return
            if action == "trial":
                if value.isascii() and value.isdigit() and len(value) <= 16:
                    text = bet_trial.confirm(chat, sender, int(value), now)
                    self.api("sendMessage", chat_id=chat, text=text)
                return
            if action in {"calendar", "day", "sport", "country", "league"}:
                try:
                    if action == "sport":
                        sport, _, picked = value.partition(":")
                        selected = date.fromisoformat(picked) if picked else day
                        if sport == "football":
                            self.send_football_groups(chat, selected)
                        elif sport == "hockey":
                            self.send_hockey_leagues(chat, selected)
                        elif sport in OTHER_LEAGUES:
                            self.send_games(chat, selected, sport)
                    elif action == "country":
                        picked, _, group = value.partition(":")
                        if group in FOOTBALL_GROUPS:
                            self.send_leagues(chat, date.fromisoformat(picked), group)
                    elif action == "league":
                        picked, _, league = value.partition(":")
                        if league in LEAGUES:
                            self.send_games(chat, date.fromisoformat(picked), "football", league=league)
                    elif action == "day":
                        self.send_sports(chat, date.fromisoformat(value))
                    else:
                        self.send_calendar(chat, date.fromisoformat(value), day)
                except (ValueError, OverflowError):
                    self.send_calendar(chat, day, day)
                return

            brief = action == "brief"
            expanded = action == "markets"
            match_data = value if brief or expanded or action == "live" else data
            picked, _, rest = match_data.partition("/")
            league, _, match_id = rest.partition("/")
            text = "Обновите список матчей."
            markup = {}
            try:
                schedule_day = date.fromisoformat(picked)
            except ValueError:
                schedule_day = None
            if schedule_day is not None and (league in LEAGUES or (league in OTHER_LEAGUES and not expanded)):
                games, missing = self.games(schedule_day, league if league in OTHER_LEAGUES else "football")
                game = next((g for g in games if g.league == league and g.id == match_id), None)
                if game:
                    if league == "nba" and game.score is not None:
                        home_points, away_points = game.score
                        text = (f"<b>{escape(game.title())}</b>\n"
                                f"Итог с учётом овертайма · {home_points}:{away_points}")
                        self.send_match_report(chat, text)
                        return
                    if league in (*LEAGUES, "nhl") and (action == "live" or game.status in football_live.ACTIVE):
                        self.queue_assistant(self.send_live_report, chat, game, match_data)
                        return
                    try:
                        if expanded:
                            text, _, _ = self.game_analysis(game, markets=True)
                            self.send_match_report(chat, text)
                            return
                        with self.recent_lock:
                            entry = self.recent_reports.get((chat, sender), {}).get((league, match_id))
                        fresh = entry and entry[0].start == game.start and now - entry[3] < timedelta(minutes=10)
                        if brief and fresh and entry[2] is not None and game.available():
                            text, pick = entry[1], entry[2]
                        else:
                            text, pick, candidates = self.game_analysis(game)
                            if candidates is None and game.available() and game.league != "nba":
                                text += "\n\n" + self.liga_snapshot(game)
                        current = datetime.now(MSK)
                        if text.startswith("<b>"):
                            self.remember_report(chat, sender, game, text, pick, current)
                        if pick:
                            if brief:
                                self.queue_assistant(self.short_report, chat, game, text, pick)
                                return
                            bet_id = bet_trial.remember(chat, sender, game, pick, current)
                            markup["reply_markup"] = {"inline_keyboard": [[
                                {"text": "Короткий разбор", "callback_data": f"brief:{match_data}"}
                            ]]}
                            if bet_id is not None:
                                text += (f"\n\nДля записи пришли скриншот купона или введи "
                                         f"<code>/stake {bet_id} 1.65 365</code> для ставки №1, подставив свои коэффициент и сумму.")
                        if league in LEAGUES:
                            keyboard = markup.setdefault("reply_markup", {"inline_keyboard": []})
                            keyboard["inline_keyboard"].append([
                                {"text": "Все рынки", "callback_data": f"markets:{match_data}"}
                            ])
                    except (ValueError, OSError, KeyError, sqlite3.Error, subprocess.SubprocessError) as error:
                        print(f"Ошибка прогноза {league}/{match_id} ({type(error).__name__}).",
                              file=sys.stderr, flush=True)
                        text = "Не удалось получить данные для прогноза. Попробуйте позже."
                elif missing:
                    text = "Часть расписания временно недоступна."
            self.send_match_report(chat, text, **markup)
        elif msg.get("photo"):
            self.queue_assistant(self.send_receipt, chat, sender, msg["photo"][-1], now)
        elif msg.get("document", {}).get("mime_type") in {"image/jpeg", "image/png"}:
            self.queue_assistant(self.send_receipt, chat, sender, msg["document"], now)
        elif msg.get("text") in (bet_trial.TITLE, "/stats"):
            self.send_statistics(chat, sender, now)
        elif msg.get("text", "").split(maxsplit=1)[:1] == ["/stake"]:
            args = msg["text"].split()
            if len(args) == 4 and re.fullmatch(r"[0-9]{1,19}", args[1]) and int(args[1]) <= bet_trial.SQLITE_MAX:
                text = bet_trial.confirm(chat, sender, int(args[1]), now, args[2], amount=args[3])
            else:
                text = "Формат команды /stake номер коэффициент сумма. Номер указан в прогнозе."
            self.api("sendMessage", chat_id=chat, text=text)
        elif msg.get("text") in (TODAY, "/today"):
            self.send_sports(chat, day)
        elif msg.get("text") == OTHER_DATES:
            self.send_calendar(chat, day, day)
        elif msg["chat"].get("type") == "private" and msg.get("text") in (SIGNALS_MENU, "/signals today"):
            self.queue_signal_scan(chat, now)
        elif msg["chat"].get("type") == "private" and msg.get("text") == "/signals":
            self.send_signal_settings(chat)
        elif msg["chat"].get("type") == "private" and msg.get("text", "").split(maxsplit=1)[:1] in (["/bank"], ["/signals"]):
            answer = bot_assistant.command(chat, msg["text"].split())
            self.api("sendMessage", chat_id=chat, text=answer)
        elif (msg["chat"].get("type") == "private" and msg.get("text") and
              (not msg["text"].startswith("/") or msg["text"].split(maxsplit=1)[0] == "/ask")):
            question = msg["text"].removeprefix("/ask").strip() if msg["text"].startswith("/ask") else msg["text"].strip()
            if re.search(r"не все матч.*провер|непроверенн\w* матч|"
                         r"(?:сигнал\w*.*пропущ|пропущ\w*.*сигнал)", question.casefold()):
                self.send_skipped_signals(chat)
            elif bot_assistant.wants_signal_scan(question):
                self.queue_signal_scan(chat, now, question)
            elif question:
                self.queue_assistant(self.ask_assistant, chat, sender, question, now)
            else:
                self.api("sendMessage", chat_id=chat, text="Напиши вопрос после /ask или обычным сообщением.")
        else:
            keyboard = [[{"text": TODAY}, {"text": OTHER_DATES}], [{"text": bet_trial.TITLE}]]
            if msg["chat"].get("type") == "private":
                keyboard[-1].append({"text": SIGNALS_MENU})
            self.api("sendMessage", chat_id=chat,
                     text=("Выбери день матчей или напиши вопрос обычным сообщением. "
                           "Для сверки ставки пришли скриншот. Сигналы — /signals, доля банка — /bank."),
                     reply_markup={"keyboard": keyboard, "resize_keyboard": True})


def load_credentials(path):
    names = ("TELEGRAM_BOT_TOKEN", "ODDS_API_KEY")
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        lines = []
    except (OSError, UnicodeError):
        sys.exit("Не удалось прочитать .env. Проверьте доступ к файлу и кодировку UTF-8.")

    for line in lines:
        name, separator, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if not separator or name not in (*names, KHL_ODDS_KEY, API_SPORTS_KEY, odds_search.ENV_KEY):
            continue
        if len(value) >= 2 and value[0] in {"'", '"'} and value[-1] == value[0]:
            value = value[1:-1].strip()
        if value:
            os.environ[name] = value

    if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        sys.exit("Заполните в файле .env: TELEGRAM_BOT_TOKEN")
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        sys.exit("Проверьте формат TELEGRAM_BOT_TOKEN в .env. Скопируйте токен целиком из BotFather.")
    return token


def process_updates(bot, updates, state, offset):
    for update in updates:
        ident = update["update_id"]
        offset = max(offset, ident + 1)
        with state:
            saved = state.execute("INSERT OR IGNORE INTO handled VALUES (?, ?)", (ident, int(time.time())))
        if saved.rowcount:
            started = time.monotonic()
            try:
                bot.handle(update)
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                location = traceback.extract_tb(error.__traceback__)[-1]
                detail = str(error) if isinstance(error, TelegramAPIError) else type(error).__name__
                print(f"Ошибка обработки обновления Telegram ({detail}, "
                      f"{Path(location.filename).name}:{location.lineno}).", file=sys.stderr, flush=True)
            finally:
                elapsed = time.monotonic() - started
                if elapsed >= 5:
                    kind = "кнопка" if update.get("callback_query") else "сообщение"
                    print(f"Медленное обновление Telegram ({kind} · {elapsed:.1f} с).",
                          file=sys.stderr, flush=True)
    return offset


def poll(bot, state):
    state.execute("CREATE TABLE IF NOT EXISTS handled (id INTEGER PRIMARY KEY, received INTEGER NOT NULL)")
    bot.api("getMe")
    print("Бот запущен. Для остановки нажмите Ctrl+C.", flush=True)
    offset = 0
    cleanup = 0
    while True:
        try:
            now = int(time.time())
            if now >= cleanup:
                with state:
                    state.execute("DELETE FROM handled WHERE received < ?", (now - 2 * 86400,))
                cleanup = now + 3600
            updates = bot.api("getUpdates", offset=offset, timeout=25, allowed_updates=["message", "callback_query"])
            offset = process_updates(bot, updates, state, offset)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
            print(f"Ошибка подключения ({type(error).__name__}). Повтор через 5 секунд.", file=sys.stderr)
            time.sleep(5)


def refresh_journals(now, stopped):
    for chat, owner in bet_trial.pending_journals(now):
        if stopped.is_set():
            return
        bet_trial.statistics_view(chat, owner, now)


def run_background(task, stopped, interval):
    while not stopped.is_set():
        try:
            task(datetime.now(MSK), stopped)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
            print(f"Ошибка фоновой проверки ({type(error).__name__}).", file=sys.stderr, flush=True)
        stopped.wait(interval)


def stop_process(_signum, _frame):
    raise KeyboardInterrupt


def main():
    signal.signal(signal.SIGTERM, stop_process)
    token = load_credentials(ROOT / ".env")
    fingerprint = hashlib.sha256(token.encode()).hexdigest()[:24]
    lock_path = Path(gettempdir()) / f"epl-telegram-{fingerprint}.lock"
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Этот Telegram-бот уже запущен.")
        state = sqlite3.connect(ROOT / "data" / "telegram-updates.sqlite3")
        stopped = Event()
        server = None
        bot = None
        try:
            try:
                server = bot_assistant.start_server()
            except OSError as error:
                print(f"Не удалось запустить Ollama ({type(error).__name__}).", file=sys.stderr, flush=True)
            bot = Bot(token)
            for task, interval in ((refresh_journals, 300), (bot.signal_cycle, 900),
                                   (bot.prepare_daily_reports, 300), (bot.live_signal_cycle, 90)):
                Thread(target=run_background, args=(task, stopped, interval), daemon=True).start()
            poll(bot, state)
        finally:
            stopped.set()
            if bot is not None:
                bot.assistant_jobs.shutdown(wait=False, cancel_futures=True)
                bot.signal_jobs.shutdown(wait=False, cancel_futures=True)
            state.close()
            if server is not None and server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
