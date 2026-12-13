"""Календарь КХЛ и прогноз на 60 минут основного времени."""

import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from html import unescape
from operator import attrgetter
from statistics import fmean
from zoneinfo import ZoneInfo

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.football.epl import distribution, goal_rate
from sports_analysis.hockey.hockey_form import ELO_FEATURES, elo_features
from sports_analysis.hockey.hockey_report import hockey_forecast, hockey_report
from sports_analysis.football.match_context import download

MSK = ZoneInfo("Europe/Moscow")
SITE = "https://www.championat.com"
ELO_HISTORY_START = 2023
ELO_MODEL = PROJECT_ROOT / "data" / "khl-elo-model.json"
INDEX = "/hockey/_superleague.html"
TOURNAMENT = "/hockey/_superleague/tournament/"
ROW = re.compile(r'<tr\b(?P<attrs>[^>]*\bjs-tournament-filter-row\b[^>]*)>(?P<cells>.*?)</tr>', re.S)
# Перенесённое начало подтверждено пользователем и источником котировок.
KICKOFF_OVERRIDES = {"1317134": datetime(2026, 12, 2, 19, 30, tzinfo=MSK)}



@dataclass(frozen=True)
class Game:
    id: str
    start: datetime
    home: str
    away: str
    score: tuple[int, int] | None
    status: str
    url: str = ""

    league = "khl"

    def title(self):
        return f"{self.start:%H:%M} МСК · {self.home} — {self.away}"

    def available(self):
        return self.status == "STATUS_SCHEDULED" and self.start > datetime.now(MSK)


def parse_calendar(html):
    games = []
    for row in ROW.finditer(html):
        cells = row["cells"]
        ident = re.search(r'(/hockey/_superleague/tournament/\d+/match/(\d+)/)', cells)
        date = re.search(r'(\d{2}\.\d{2}\.\d{4})\s+(?:&nbsp;\s*)?(\d{2}:\d{2})', cells)
        names = re.findall(r'<span class="table-item__name">([^<]+)</span>', cells)
        if not ident or not date or len(names) != 2:
            raise ValueError("Не удалось разобрать строку календаря КХЛ.")
        start = datetime.strptime(" ".join(date.groups()), "%d.%m.%Y %H:%M").replace(tzinfo=MSK)
        start = KICKOFF_OVERRIDES.get(ident[2], start)
        home, away = (unescape(name).strip() for name in names)
        score = None
        status = "STATUS_SCHEDULED"
        if 'data-played="1"' in row["attrs"]:
            status = "STATUS_FINAL"
            result = re.search(r'class="stat-results__count-main">\s*(\d+)\s*:\s*(\d+)', cells)
            extension = re.search(r'class="stat-results__count-ext">\s*([^<]+)', cells)
            if result:
                hg, ag = map(int, result.groups())
                if not extension:
                    score = hg, ag
                elif extension[1].strip() in {"ОТ", "Б", "БУЛ", "БУЛ."} and abs(hg - ag) == 1:
                    # После ничьей в основное время в итоговый счёт добавляется одна шайба победителю.
                    score = min(hg, ag), min(hg, ag)
        games.append(Game(ident[2], start, home, away, score, status, SITE + ident[1]))
    if not games:
        raise ValueError("Источник не вернул календарь КХЛ.")
    return games


@lru_cache(maxsize=12)
def calendar(path, refresh_bucket):
    html = download(SITE + path + "calendar/").decode("utf-8")
    return parse_calendar(html), html


@lru_cache(maxsize=2)
def tournaments(refresh_bucket):
    index = download(SITE + INDEX).decode("utf-8")
    current = re.search(r"\btournir_id:\s*'(\d+)'", index)
    if not current:
        raise ValueError("Не найден текущий турнир КХЛ.")
    _, html = calendar(f"{TOURNAMENT}{current[1]}/", refresh_bucket)
    widget = re.search(r'<script id="header-widget-props"[^>]*>\s*(.*?)\s*</script>', html, re.S)
    if not widget:
        raise ValueError("Не найден список сезонов КХЛ.")
    return json.loads(widget[1])["headerData"]["tournaments"]


def season_calendars(day, *, include_previous=False):
    bucket = int(time.monotonic() // 180)
    year = day.year - (day.month < 8)
    seasons = {f"{year}/{year + 1}"}
    if include_previous:
        seasons.add(f"{year - 1}/{year}")
    return [calendar(tournament["link"], bucket)[0]
            for season in tournaments(bucket) if season["year"] in seasons
            for tournament in season["tournaments"]
            if tournament["link"].startswith(TOURNAMENT)
            and any(word in tournament["name"].casefold() for word in ("чемпионат", "плей-офф"))]


def schedule(day):
    return sorted((game for games in season_calendars(day) for game in games
                   if game.start.date() == day), key=lambda game: game.start)


def goal_rates(game, history):
    previous = sorted((g for g in history if g.start.date() < game.start.date() and g.score is not None),
                      key=lambda g: g.start)
    if len(previous) < 60:
        raise ValueError("Недостаточно результатов КХЛ для расчёта.")
    league_home = fmean(g.score[0] for g in previous[-300:])
    league_away = fmean(g.score[1] for g in previous[-300:])
    home = [g.score for g in previous if g.home == game.home][-20:]
    away = [g.score for g in previous if g.away == game.away][-20:]
    if len(home) < 3 or len(away) < 3:
        raise ValueError("Недостаточно результатов одной из команд КХЛ.")

    def adjusted(slot, league):
        # Десять матчей со средним лиги сглаживают короткую домашнюю и выездную форму.
        return (sum(score[slot] for score in home + away) + 10 * league) / (len(home) + len(away) + 10)

    return adjusted(0, league_home), adjusted(1, league_away)


def probabilities(home_rate, away_rate):
    outcomes = [0.0, 0.0, 0.0]
    over = home_minus = away_minus = 0.0
    for h, hp in enumerate(distribution(home_rate)):
        for a, ap in enumerate(distribution(away_rate)):
            p = hp * ap
            outcomes[0 if h > a else 2 if a > h else 1] += p
            if h + a >= 6:
                over += p
            if h >= a + 2:
                home_minus += p
            if a >= h + 2:
                away_minus += p
    return outcomes, over, home_minus, away_minus


@lru_cache(maxsize=1)
def load_elo_model():
    model = json.loads(ELO_MODEL.read_text(encoding="utf-8"))
    if model["features"] != list(ELO_FEATURES):
        raise ValueError("Неподходящая версия модели Elo КХЛ.")
    return model


def elo_goal_rates(game, rates, seasons, *, model=None):
    if model is None:
        model = load_elo_model()
    if game.start.date() <= date.fromisoformat(model["last_training_date"]):
        raise ValueError("Дата матча попадает в обучение модели Elo КХЛ.")
    home, away = elo_features(game, rates, seasons, attrgetter("home", "away"))
    return goal_rate(model, home)[0], goal_rate(model, away)[0]


def score_rates(game, previous, current, older, *, model=None):
    base = goal_rates(game, previous + current)
    if older is None:
        return base, base, "базовая модель"
    return base, elo_goal_rates(game, base, [*older, previous, current], model=model), "Elo и отдых"


def forecast_markets(game, previous, current, older, *, model=None):
    base, spreads, label = score_rates(game, previous, current, older, model=model)
    outcome, _, home_minus, away_minus = probabilities(*spreads)
    over = 1 - sum(distribution(sum(base))[:6])
    return outcome, over, home_minus, away_minus, label


def forecast(game):
    if not game.available():
        return {"error": "Предматчевый прогноз на этот матч недоступен."}
    day = game.start.date()
    year = day.year - (day.month < 8)
    current = [item for games in season_calendars(day) for item in games]
    previous = [item for games in season_calendars(date(year - 1, 11, 30)) for item in games]
    try:
        older = [[item for games in season_calendars(date(season, 11, 30)) for item in games]
                 for season in range(ELO_HISTORY_START, year - 1)]
        if not current or not previous or any(not games for games in older):
            raise ValueError("Не хватает архивных сезонов КХЛ.")
        base, spreads, form_label = score_rates(game, previous, current, older)
    except (OSError, ValueError, KeyError) as error:
        print(f"Исход и форы КХЛ: использована базовая модель ({type(error).__name__}).", file=sys.stderr)
        try:
            base, spreads, form_label = score_rates(game, previous, current, None)
        except ValueError as fallback_error:
            return {"error": str(fallback_error)}
    if not game.available():
        return {"error": "Предматчевый прогноз на этот матч недоступен."}
    outcome, _, home_minus, away_minus = probabilities(*spreads)
    total_rate = sum(base)
    over = 1 - sum(distribution(total_rate)[:6])
    forecast = hockey_forecast(game, "КХЛ", outcome, over, home_minus, away_minus,
                               history=previous + current, team_ids=attrgetter("home", "away"),
                               form_label=form_label)
    return forecast | {"total_rate": total_rate, "spread_rates": spreads}


def report(game, *, on_pick=None, on_candidates=None):
    return hockey_report(game, forecast(game), on_pick=on_pick, on_candidates=on_candidates)
