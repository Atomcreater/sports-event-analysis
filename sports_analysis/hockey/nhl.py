"""Календарь НХЛ и прогноз на 60 минут основного времени."""

import gzip
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from operator import attrgetter
from statistics import fmean
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.football.epl import distribution, goal_rate
from sports_analysis.hockey.hockey_form import ELO_FEATURES, elo_features
from sports_analysis.hockey.hockey_report import hockey_forecast, hockey_report
from sports_analysis.football.match_context import download

MSK = ZoneInfo("Europe/Moscow")
EASTERN = ZoneInfo("America/New_York")
MORNING_CUTOFF = 9
SCHEDULE_API = "https://api-web.nhle.com/v1/schedule/"
SCORE_API = "https://api-web.nhle.com/v1/score/"
RESULTS_API = "https://api.nhle.com/stats/rest/en/game"
TOTAL_HISTORY_START = 2023
TOTAL_MODEL = PROJECT_ROOT / "data" / "nhl-total-model.json"
# Подбор на сезонах 2024/25–2025/26 перед проверкой на матчах сезона 2026/27.
AWAY_MARGIN_CALIBRATION = 0.19904744501944535
# Поправки для победы в две шайбы, подобранные на сезонах 2024/25–2025/26.
HOME_RECENT_MARGIN_WEIGHT = 0.01
AWAY_RECENT_MARGIN_WEIGHT = 0.015
NAMES = {
    "ANA": "Анахайм", "BOS": "Бостон", "BUF": "Баффало", "CAR": "Каролина",
    "CBJ": "Коламбус", "CGY": "Калгари", "CHI": "Чикаго", "COL": "Колорадо",
    "DAL": "Даллас", "DET": "Детройт", "EDM": "Эдмонтон", "FLA": "Флорида",
    "LAK": "Лос-Анджелес", "MIN": "Миннесота", "MTL": "Монреаль", "NJD": "Нью-Джерси",
    "NSH": "Нэшвилл", "NYI": "Нью-Йорк Айлендерс", "NYR": "Нью-Йорк Рейнджерс",
    "OTT": "Оттава", "PHI": "Филадельфия", "PIT": "Питтсбург", "SEA": "Сиэтл",
    "SJS": "Сан-Хосе", "STL": "Сент-Луис", "TBL": "Тампа-Бэй", "TOR": "Торонто",
    "UTA": "Юта", "VAN": "Ванкувер", "VGK": "Вегас", "WPG": "Виннипег", "WSH": "Вашингтон",
}


@dataclass(frozen=True)
class Game:
    id: str
    start: datetime
    home: str
    away: str
    status: str
    season: int
    home_id: int
    away_id: int
    odds_teams: tuple[str, str] = ("", "")

    league = "nhl"

    def title(self):
        return f"{self.start:%H:%M} МСК · {self.home} — {self.away}"

    def available(self):
        return self.status == "STATUS_SCHEDULED" and self.start > datetime.now(MSK)


@dataclass(frozen=True)
class Result:
    start: datetime
    home_id: int
    away_id: int
    score: tuple[int, int]


def parse_schedule(payload, day, *, include_early=False):
    morning = datetime(day.year, day.month, day.day, MORNING_CUTOFF, tzinfo=MSK)
    start_of_window = morning.replace(hour=0) if include_early else morning
    end_of_window = morning + timedelta(days=1)
    games = {}
    for week_day in payload["gameWeek"]:
        for row in week_day["games"]:
            start = datetime.fromisoformat(row["startTimeUTC"]).astimezone(MSK)
            if not start_of_window <= start < end_of_window or row["gameType"] not in (2, 3):
                continue
            home, away = row["homeTeam"], row["awayTeam"]
            status = {
                "FUT": "STATUS_SCHEDULED", "PRE": "STATUS_SCHEDULED",
                "LIVE": "STATUS_IN_PROGRESS", "CRIT": "STATUS_IN_PROGRESS",
                "FINAL": "STATUS_FINAL", "OFF": "STATUS_FINAL",
            }.get(row["gameState"], "STATUS_UNKNOWN")
            if row.get("gameScheduleState") in {"PPD", "CNCL"}:
                status = "STATUS_POSTPONED"
            ident = str(row["id"])
            odds_teams = tuple(" ".join(team.get(key, {}).get("default", "")
                                        for key in ("placeName", "commonName")).strip()
                               for team in (home, away))
            games[ident] = Game(ident, start, NAMES.get(home["abbrev"], home["abbrev"]),
                               NAMES.get(away["abbrev"], away["abbrev"]), status,
                               row["season"], home["id"], away["id"], odds_teams)
    return sorted(games.values(), key=lambda game: game.start)


@lru_cache(maxsize=4)
def daily_games(day, refresh_bucket, include_early=False):
    # Ранние матчи по МСК относятся к предыдущей дате в календаре НХЛ.
    source_day = day - timedelta(days=1) if include_early else day
    payload = json.loads(download(f"{SCHEDULE_API}{source_day.isoformat()}"))
    return parse_schedule(payload, day, include_early=include_early)


def schedule(day, *, now=None):
    now = datetime.now(MSK) if now is None else now.astimezone(MSK)
    include_early = day == now.date() and now.hour < MORNING_CUTOFF
    games = daily_games(day, int(time.monotonic() // 90), include_early)
    cutoff = now.replace(hour=MORNING_CUTOFF, minute=0, second=0, microsecond=0)
    return [game for game in games if not include_early or game.start >= cutoff
            or (game.start > now and game.status == "STATUS_SCHEDULED")]


def parse_results(payload):
    results = []
    for row in payload["data"]:
        if row["gameStateId"] != 7 or row["gameType"] not in (2, 3):
            continue
        home, away = row["homeScore"], row["visitingScore"]
        if home is None or away is None or row["period"] < 3:
            continue
        if row["period"] > 3:
            if abs(home - away) != 1:
                continue
            # Гол в овертайме или зачётная шайба за буллиты исключаются из счёта за 60 минут.
            home = away = min(home, away)
        start = datetime.fromisoformat(row["easternStartTime"]).replace(tzinfo=EASTERN).astimezone(MSK)
        results.append(Result(start, row["homeTeamId"], row["visitingTeamId"], (home, away)))
    return results


@lru_cache(maxsize=8)
def season_results(season, refresh_bucket):
    params = urlencode({"limit": 1600, "cayenneExp": f"season={season} and gameType>=2 and gameType<=3"})
    try:
        payload = json.loads(download(f"{RESULTS_API}?{params}"))
    except (OSError, ValueError):
        snapshot = TOTAL_MODEL.parent / "nhl-results" / f"{season}.json.gz"
        if not snapshot.is_file():
            raise
        with gzip.open(snapshot, "rt", encoding="utf-8") as stream:
            payload = json.load(stream)
    if payload["total"] > len(payload["data"]):
        raise ValueError("Источник вернул неполный архив НХЛ.")
    return parse_results(payload)


@lru_cache(maxsize=64)
def scoreboard_results(day, refresh_bucket):
    results = []
    try:
        games = json.loads(download(f"{SCORE_API}{day.isoformat()}"))["games"]
        for game in games:
            if game["gameState"] not in {"OFF", "FINAL"} or game["gameType"] not in (2, 3):
                continue
            home, away = game["homeTeam"], game["awayTeam"]
            score = home["score"], away["score"]
            period = game["gameOutcome"]["lastPeriodType"]
            if period in {"OT", "SO"} and abs(score[0] - score[1]) == 1:
                score = (min(score),) * 2
            elif period != "REG":
                continue
            start = datetime.fromisoformat(game["startTimeUTC"]).astimezone(MSK)
            results.append(Result(start, home["id"], away["id"], score))
    except (OSError, ValueError, KeyError, TypeError):
        return tuple(results)
    return tuple(results)


def supplement_results(game, history, refresh_bucket):
    eastern_days = [match.start.astimezone(EASTERN).date() for match in history
                    if match.start.date() < game.start.date()]
    end = min(game.start.astimezone(EASTERN).date(), datetime.now(EASTERN).date())
    first = max(max(eastern_days, default=end), end - timedelta(days=13))
    days = [first + timedelta(days=offset) for offset in range((end - first).days + 1)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        extra_days = pool.map(scoreboard_results, days, [refresh_bucket] * len(days))
        combined = {(g.start.date(), g.home_id, g.away_id): g for g in history}
        for matches in extra_days:
            for match in matches:
                if match.start.date() < game.start.date():
                    combined[(match.start.date(), match.home_id, match.away_id)] = match
    return tuple(combined.values())


def goal_rates(game, history):
    previous = sorted((g for g in history if g.start.date() < game.start.date() and g.score is not None),
                      key=lambda g: g.start)
    if len(previous) < 60:
        raise ValueError("Недостаточно результатов НХЛ для расчёта.")
    league_home = fmean(g.score[0] for g in previous[-300:])
    league_away = fmean(g.score[1] for g in previous[-300:])
    home = [g.score for g in previous if g.home_id == game.home_id][-20:]
    away = [g.score for g in previous if g.away_id == game.away_id][-20:]
    if len(home) < 3 or len(away) < 3:
        raise ValueError("Недостаточно результатов одной из команд НХЛ.")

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


def calibrated_away_margin(home_rate, away_rate, away_minus):
    # Перераспределяем часть вероятности выездной победы в одну шайбу
    # в победу в две и более, сохраняя исход и вероятность встречной форы.
    by_one = sum(h * a for h, a in zip(distribution(home_rate), distribution(away_rate)[1:]))
    return away_minus + AWAY_MARGIN_CALIBRATION * by_one


def recent_margin_gap(game, history):
    day = game.start.date()
    margins = {game.home_id: [], game.away_id: []}
    for match in sorted(history, key=attrgetter("start")):
        if match.start.date() >= day or match.score is None:
            continue
        home, away = match.score
        if match.home_id in margins:
            margins[match.home_id].append(home - away)
        if match.away_id in margins:
            margins[match.away_id].append(away - home)
    if not all(margins.values()):
        return None
    return fmean(margins[game.home_id][-12:]) - fmean(margins[game.away_id][-12:])


def spread_probabilities(game, history, rates, outcomes, home_minus, away_minus):
    home_rate, away_rate = rates
    away_minus = calibrated_away_margin(home_rate, away_rate, away_minus)
    gap = recent_margin_gap(game, history)
    if gap is None:
        return home_minus, away_minus
    residual = gap - (home_rate - away_rate)
    home_minus = home_minus + HOME_RECENT_MARGIN_WEIGHT * residual
    away_minus = away_minus - AWAY_RECENT_MARGIN_WEIGHT * residual
    return min(outcomes[0], max(0.0, home_minus)), min(outcomes[2], max(0.0, away_minus))


def season_id(year):
    return year * 10000 + year + 1


@lru_cache(maxsize=1)
def load_total_model():
    model = json.loads(TOTAL_MODEL.read_text(encoding="utf-8"))
    if model["features"] != list(ELO_FEATURES):
        raise ValueError("Неподходящая версия модели тотала НХЛ.")
    return model


def elo_goal_rates(game, rates, seasons):
    model = load_total_model()
    if game.start.date() <= datetime.fromisoformat(model["last_training_date"]).date():
        raise ValueError("Дата матча попадает в обучение модели тотала НХЛ.")
    home, away = elo_features(game, rates, seasons, attrgetter("home_id", "away_id"))
    return goal_rate(model, home)[0], goal_rate(model, away)[0]


def total_over_probability(game, rates, seasons):
    combined = sum(elo_goal_rates(game, rates, seasons))
    return 1 - sum(distribution(combined)[:6])


def forecast(game):
    if not game.available():
        return {"error": "Предматчевый прогноз на этот матч недоступен."}
    bucket = int(time.monotonic() // 300)
    start_year = game.season // 10000
    previous = season_results(season_id(start_year - 1), 0)
    current = season_results(game.season, bucket)
    history = supplement_results(game, previous + current, bucket)
    try:
        home_rate, away_rate = goal_rates(game, history)
    except ValueError as error:
        return {"error": str(error)}
    outcome, over, home_minus, away_minus = probabilities(home_rate, away_rate)
    home_minus, away_minus = spread_probabilities(
        game, history, (home_rate, away_rate), outcome, home_minus, away_minus)
    total_label = "Elo и отдых"
    total_rate = home_rate + away_rate
    try:
        older = [season_results(season_id(year), 0)
                 for year in range(TOTAL_HISTORY_START, start_year - 1)]
        first_current_day = datetime(start_year, 7, 1, tzinfo=MSK)
        current_history = tuple(m for m in history if m.start >= first_current_day)
        calibrated = elo_goal_rates(game, (home_rate, away_rate), [*older, previous, current_history])
        total_rate = sum(calibrated)
        over = 1 - sum(distribution(total_rate)[:6])
    except (OSError, ValueError, KeyError) as error:
        print(f"Тотал НХЛ: использована базовая модель ({type(error).__name__}).", file=sys.stderr)
        total_label = "базовая модель"
    if not game.available():
        return {"error": "Предматчевый прогноз на этот матч недоступен."}

    forecast = hockey_forecast(game, "НХЛ", outcome, over, home_minus, away_minus,
                           history=history, team_ids=attrgetter("home_id", "away_id"),
                           total_label=total_label)
    forecast.update(total_rate=total_rate, spread_rates=(home_rate, away_rate))
    latest = max(match.start for match in history if match.start.date() < game.start.date())
    forecast["context"] += f"Последний матч в архиве НХЛ · {latest:%d.%m} МСК.\n\n"
    return forecast


def report(game, *, on_pick=None, on_candidates=None):
    return hockey_report(game, forecast(game), on_pick=on_pick, on_candidates=on_candidates)
