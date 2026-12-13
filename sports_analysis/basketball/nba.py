"""NBA schedule, box-score history and pregame probabilities (including overtime)."""
import argparse
import csv
import json
import math
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, time as clock, timedelta
from functools import lru_cache
from html import escape
from io import StringIO
from itertools import groupby
from pathlib import Path
from statistics import NormalDist, fmean, pstdev
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.odds import fonbet_odds
from sports_analysis.football.epl import DEFAULT_MIN_EV, market_candidates, market_label, pick_priority, supported_handicap, total_line
from sports_analysis.odds.espn_odds import draftkings_quotes, match_competition
from sports_analysis.football.match_context import download

DATA = PROJECT_ROOT / "data" / "nba"
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
BOX = "https://www.boxscorelab.com/downloads"
MSK = ZoneInfo("Europe/Moscow")
EASTERN = ZoneInfo("America/New_York")
MORNING_CUTOFF = 9
TEAM_CODES = {"GS": "GSW", "NY": "NYK", "NO": "NOP", "SA": "SAS", "UTAH": "UTA",
              "WSH": "WAS", "PHO": "PHX", "BRK": "BKN"}
NAMES = dict(zip(
    "ATL BKN BOS CHA CHI CLE DAL DEN DET GSW HOU IND LAC LAL MEM MIA MIL MIN NOP NYK OKC ORL PHI PHX POR SAC SAS TOR UTA WAS".split(),
    ("Атланта Хокс", "Бруклин Нетс", "Бостон Селтикс", "Шарлотт Хорнетс",
     "Чикаго Буллз", "Кливленд Кавальерс", "Даллас Маверикс", "Денвер Наггетс",
     "Детройт Пистонс", "Голден Стэйт Уорриорз", "Хьюстон Рокетс", "Индиана Пэйсерс",
     "Лос-Анджелес Клипперс", "Лос-Анджелес Лейкерс", "Мемфис Гриззлис", "Майами Хит",
     "Милуоки Бакс", "Миннесота Тимбервулвз", "Нью-Орлеан Пеликанс", "Нью-Йорк Никс",
     "Оклахома-Сити Тандер", "Орландо Мэджик", "Филадельфия Севенти Сиксерс",
     "Финикс Санз", "Портленд Трэйл Блэйзерс", "Сакраменто Кингз", "Сан-Антонио Спёрс",
     "Торонто Рэпторс", "Юта Джаз", "Вашингтон Уизардс"),
))


def code(name):
    return TEAM_CODES.get(name, name)


@dataclass(frozen=True)
class Game:
    id: str
    start: datetime
    home_code: str
    away_code: str
    status: str
    season: int
    score: tuple[int, int] | None = None
    neutral: bool = False

    league = "nba"

    @property
    def home(self):
        return NAMES[self.home_code]

    @property
    def away(self):
        return NAMES[self.away_code]

    @property
    def day(self):
        return self.start.astimezone(EASTERN).date()

    def title(self):
        return f"{self.start.astimezone(MSK):%H:%M} МСК · {self.home} — {self.away}"

    def available(self):
        return self.status == "STATUS_SCHEDULED" and self.start > datetime.now(MSK)


@dataclass(frozen=True)
class Score:
    season: int
    day: date
    home: str
    away: str
    home_points: int
    away_points: int


def year_name(season):
    return f"{season}-{(season + 1) % 100:02d}"


def box_results(data, season):
    pairs = defaultdict(list)
    for row in csv.DictReader(StringIO(data.decode("utf-8-sig"))):
        home = row["home"] == "True"
        if row["season"] != year_name(season) or row["home"] not in {"True", "False"}:
            raise ValueError("Некорректная запись архива НБА.")
        team, opponent = code(row["team"]), code(row["opponent"])
        host, guest = (team, opponent) if home else (opponent, team)
        points = int(row["points"]), int(row["opponent_points"])
        day = date.fromisoformat(row["game_date"])
        score = Score(season, day, host, guest, *(points if home else points[::-1]))
        pairs[score].append(home)
    rows = []
    for score, sides in pairs.items():
        if sorted(sides) == [False, True]:
            rows.append(score)
            continue
        reverse = Score(season, score.day, score.away, score.home, score.away_points, score.home_points)
        if sides != [False] or pairs.get(reverse) != [False]:
            raise ValueError("В архиве НБА нет согласованной пары строк по каждому матчу.")
        # Both rows mark a neutral game as away, so it cannot train home advantage.
    if not rows:
        raise ValueError("Архив результатов НБА пуст.")
    rows.sort(key=lambda score: (score.day, score.home, score.away))
    if (len({(r.day, r.home, r.away) for r in rows}) != len(rows)
            or any(r.home not in NAMES or r.away not in NAMES or r.home == r.away
                   or min(r.home_points, r.away_points) <= 0 or r.home_points == r.away_points for r in rows)):
        raise ValueError("Некорректные результаты НБА.")
    return rows


@lru_cache(maxsize=32)
def scoreboard(day, bucket):
    return json.loads(download(f"{ESPN}/scoreboard?dates={day:%Y%m%d}"))["events"]


def parse_game(event):
    season = event["season"]
    if season["type"] not in {2, 3}:
        return None
    comp = event["competitions"][0]
    state = comp["status"]["type"]
    sides = {row["homeAway"]: row for row in comp["competitors"]}
    teams = tuple(code(sides[side]["team"]["abbreviation"]) for side in ("home", "away"))
    if any(team not in NAMES for team in teams) or teams[0] == teams[1]:
        return None
    start = datetime.fromisoformat(event["date"].replace("Z", "+00:00")).astimezone(MSK)
    score = None
    status = state["name"]
    if state.get("completed") and status in {"STATUS_FINAL", "STATUS_FINAL_OT"}:
        points = tuple(int(sides[side]["score"]) for side in ("home", "away"))
        if min(points) > 0 and points[0] != points[1]:
            score, status = points, "STATUS_FINAL"
    return Game(str(event["id"]), start, *teams, status, season["year"] - 1, score, bool(comp.get("neutralSite")))


def regulation_score(event, final_score):
    comp = event["competitions"][0]
    sides = {row["homeAway"]: row for row in comp["competitors"]}
    try:
        periods = [[int(quarter["value"]) for quarter in sides[side]["linescores"]]
                   for side in ("home", "away")]
        if all(len(values) >= 4 for values in periods) and tuple(map(sum, periods)) == final_score:
            return tuple(sum(values[:4]) for values in periods)
    except (KeyError, ValueError, TypeError):
        pass
    if comp["status"].get("period") == 4:
        return final_score
    return None


def source_dates(start, end):
    first, last = start.astimezone(EASTERN).date(), (end - timedelta(microseconds=1)).astimezone(EASTERN).date()
    return [first + timedelta(days=offset) for offset in range((last-first).days + 1)]


def schedule(day, *, now=None):
    now = datetime.now(MSK) if now is None else now.astimezone(MSK)
    morning = datetime.combine(day, clock(MORNING_CUTOFF), MSK)
    start = morning.replace(hour=0) if day == now.date() and now.hour < MORNING_CUTOFF else morning
    end = morning + timedelta(days=1)
    events = (event for date_et in source_dates(start, end)
              for event in scoreboard(date_et, int(time.monotonic() // 90)))
    games = {game.id: game for event in events if (game := parse_game(event)) and start <= game.start < end}
    return sorted(games.values(), key=lambda game: game.start)


@lru_cache(maxsize=2)
def archive(stamp):
    with (DATA / "games.csv").open(newline="", encoding="utf-8") as file:
        return tuple(Score(int(season), date.fromisoformat(day), home, away, int(hp), int(ap))
                     for season, day, home, away, hp, ap in list(csv.reader(file))[1:])


@lru_cache(maxsize=2)
def fresh_results(season, bucket):
    return box_results(download(f"{BOX}/{year_name(season)}-team-game-results.csv"), season)


def latest_history(day):
    history = archive((DATA / "games.csv").stat().st_mtime_ns)
    # The current-season CSV is the fall-back. Its date is reported if live refresh fails.
    now = datetime.now(EASTERN).date()
    current_season = now.year - (now.month < 9)
    start = max(row.day for row in history) + timedelta(days=1)
    if start <= now - timedelta(days=4):
        try:
            fresh = fresh_results(current_season, int(time.monotonic() // (4 * 3600)))
            history = tuple(row for row in history if row.season != current_season) + tuple(fresh)
            start = max(row.day for row in history) + timedelta(days=1)
        except (OSError, ValueError, KeyError):
            pass
    merged = {(row.day, row.home, row.away): row for row in history if row.day < day}
    end = min(day, now + timedelta(days=1))
    start = max(start, end - timedelta(days=3))
    for offset in range(max(0, (end - start).days)):
        try:
            events = scoreboard(start + timedelta(days=offset), int(time.monotonic() // 300))
            for event in events:
                game = parse_game(event)
                if (game and game.score and game.day < day
                        and event["season"]["type"] == 2 and not game.neutral):
                    key = game.day, game.home_code, game.away_code
                    merged[key] = Score(game.season, *key, *game.score)
        except (OSError, ValueError, KeyError):
            continue
    return sorted(merged.values(), key=lambda row: row.day)


class Form:
    def __init__(self):
        self.teams = defaultdict(lambda: deque(maxlen=32))
        self.league = deque(maxlen=400)

    def update(self, match):
        self.teams[match.home].append((match.day, match.home_points, match.away_points))
        self.teams[match.away].append((match.day, match.away_points, match.home_points))
        self.league.append((match.home_points + match.away_points) / 2)

    def features(self, day, home, away):
        average = fmean(self.league) if self.league else 113.0

        def team(name):
            games = [row for row in self.teams[name] if day > row[0] and (day - row[0]).days <= 220]
            n = len(games)
            scored = (sum(row[1] for row in games) + 10 * average) / (n + 10)
            allowed = (sum(row[2] for row in games) + 10 * average) / (n + 10)
            recent = games[-8:]
            short_net = sum(row[1] - row[2] for row in recent) / (len(recent) + 5)
            b2b = bool(games and (day - games[-1][0]).days == 1)
            return scored, allowed, short_net, float(b2b)

        hf, ha, hr, hb = team(home)
        af, aa, ar, ab = team(away)
        return (hf - ha - af + aa, hr - ar, hb - ab,
                hf + ha + af + aa - 4 * average, 2 * average, hb + ab)


def observations(results):
    form = Form()
    for day, group in groupby(results, key=lambda game: game.day):
        daily = list(group)
        for game in daily:
            yield game, form.features(day, game.home, game.away)
        for game in daily:
            form.update(game)


def fit(rows, feature_ids, target):
    xs = [[features[i] for i in feature_ids] for _, features in rows]
    ys = [target(game) for game, _ in rows]
    means = list(map(fmean, zip(*xs)))
    scales = [pstdev(col) or 1 for col in zip(*xs)]
    cols = [[(value - mu) / scale for value in col] for col, mu, scale in zip(zip(*xs), means, scales)]
    intercept = fmean(ys)
    residual = [y - intercept for y in ys]
    coefficients = [0.0] * len(cols)
    for _ in range(60):
        largest = 0.0
        for i, col in enumerate(cols):
            change = (sum(x * error for x, error in zip(col, residual))
                      - .03 * len(rows) * coefficients[i]) / (sum(x*x for x in col) + .03 * len(rows))
            coefficients[i] += change
            residual = [error - change * x for x, error in zip(col, residual)]
            largest = max(largest, abs(change))
        if largest < 1e-8:
            break
    return dict(feature_ids=feature_ids, means=means, scales=scales, coefficients=coefficients,
                intercept=intercept, sigma=pstdev(residual))


def predict(model, features):
    return model["intercept"] + sum(weight * (features[i] - mu) / scale
                                    for i, weight, mu, scale in zip(model["feature_ids"], model["coefficients"],
                                                                   model["means"], model["scales"]))


def margin(game):
    return game.home_points - game.away_points


def total(game):
    return game.home_points + game.away_points


def train(rows):
    return {"margin": fit(rows, (0, 1, 2), margin),
            "total": fit(rows, (3, 4, 5), total)}


def train_model(source):
    games = sorted((row for path in sorted(source.glob("*.csv"))
                    for row in box_results(path.read_bytes(), int(path.stem.split("-")[0]))),
                   key=lambda row: row.day)
    rows = list(observations(games))
    season = max(game.season for game in games)
    training = [item for item in rows if item[0].season < season - 1]
    model = train(training)
    for label, chosen in (("validation", season - 1), ("holdout", season)):
        test = [item for item in rows if item[0].season == chosen]
        home_hits, baseline_brier, brier_values, margin_errors, total_errors, margins, totals = ([] for _ in range(7))
        for game, features in test:
            m = predict(model["margin"], features)
            t = predict(model["total"], features)
            probability = market_probability("H", m, t, model["margin"]["sigma"], model["total"]["sigma"])[0]
            base = market_probability("H", model["margin"]["intercept"], t,
                                      model["margin"]["sigma"], model["total"]["sigma"])[0]
            actual = margin(game) > 0
            home_hits.append((probability >= .5) == actual)
            brier_values.append((probability - actual) ** 2)
            baseline_brier.append((base - actual) ** 2)
            margin_errors.append(abs(m - margin(game)))
            total_errors.append(abs(t - total(game)))
            margins.append(abs(model["margin"]["intercept"] - margin(game)))
            totals.append(abs(model["total"]["intercept"] - total(game)))
        print(label, chosen, len(test), f"accuracy={fmean(home_hits):.3f}",
              f"Brier={fmean(brier_values):.4f}/{fmean(baseline_brier):.4f}",
              f"margin_MAE={fmean(margin_errors):.2f}/{fmean(margins):.2f}",
              f"total_MAE={fmean(total_errors):.2f}/{fmean(totals):.2f}")
    # Refit on completed seasons once the fixed recipe has been evaluated.
    complete = [item for item in rows if item[0].season < season]
    model = train(complete)
    model.update(training_games=len(complete), last_training_date=complete[-1][0].day.isoformat(),
                 source="BoxScore Lab · NBA Stats")
    DATA.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=DATA) as directory:
        model_path, games_path = Path(directory) / "model.json", Path(directory) / "games.csv"
        model_path.write_text(json.dumps(model, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        with games_path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(("season", "day", "home", "away", "home_points", "away_points"))
            writer.writerows((g.season, g.day, g.home, g.away, g.home_points, g.away_points) for g in games)
        games_path.replace(DATA / games_path.name)
        model_path.replace(DATA / model_path.name)


def market_probability(key, expected_margin, expected_total, margin_sigma, total_sigma):
    margins = NormalDist(expected_margin, margin_sigma)
    home, away = 1 - margins.cdf(.5), margins.cdf(-.5)
    if key in {"H", "A"}:
        chance = (home if key == "H" else away) / (home + away)
        return chance, 1 - chance
    line = total_line(key)
    if not line:
        return None
    side, direction, quarters = line
    if quarters % 2 or side not in {"total", "handicap"}:
        return None
    point = quarters / 4
    if side == "handicap":
        distribution = margins if direction == "home" else NormalDist(-expected_margin, margin_sigma)
        threshold, over = -point, True
    else:
        distribution = NormalDist(expected_total, total_sigma)
        threshold, over = point, direction == "over"
    if threshold.is_integer():
        below, above = distribution.cdf(threshold - .5), 1 - distribution.cdf(threshold + .5)
    else:
        below = distribution.cdf(threshold)
        above = 1 - below
    if side == "handicap":
        # Final NBA margins cannot be zero once overtime is included.
        tie = 1 - home - away
        below -= tie if threshold > 0 else 0
        above -= tie if threshold < 0 else 0
        below, above = max(0, below)/(1-tie), max(0, above)/(1-tie)
    return (above, below) if over else (below, above)


def forecast(game):
    if not game.available():
        return {"error": "Предматчевый прогноз на этот матч недоступен."}
    model = json.loads((DATA / "model.json").read_text())
    if game.day <= date.fromisoformat(model["last_training_date"]):
        return {"error": "Эта дата предшествует обучению модели НБА."}
    history = latest_history(game.day)
    form = Form()
    for row in history:
        form.update(row)
    if not history or not form.teams[game.home_code] or not form.teams[game.away_code]:
        return {"error": "В архиве недостаточно результатов одной из команд НБА."}
    features = form.features(game.day, game.home_code, game.away_code)
    stats = []
    for team in (game.home_code, game.away_code):
        recent = list(form.teams[team])[-5:]
        stats.append(f"{NAMES[team]} · {sum(h > a for _, h, a in recent)}/{len(recent)} побед "
                     f"· очки {fmean(h for _, h, _ in recent):.1f} — {fmean(a for _, _, a in recent):.1f}")
    expected_margin = predict(model["margin"], features)
    if game.neutral:
        expected_margin -= model["margin"]["intercept"]
    return {"margin": expected_margin, "total": predict(model["total"], features),
            "margin_sigma": model["margin"]["sigma"], "total_sigma": model["total"]["sigma"],
            "form": stats, "latest": history[-1].day.isoformat()}


def espn_prices(game):
    event = next((e for e in scoreboard(game.day, int(time.monotonic() // 90))
                  if str(e["id"]) == game.id), None)
    if event is None:
        return {}
    comp = match_competition(game, {"header": {"competitions": event["competitions"]}})
    if comp is None or not game.available():
        return {}
    return dict(draftkings_quotes({"odds": comp.get("odds")}, "close", two_way=True))


def match_prices(game):
    prices = {}
    for book, fetch in (("DraftKings через ESPN", espn_prices),
                        ("Фонбет", lambda match: fonbet_odds.prematch_prices(match, two_way=True))):
        try:
            for key, price in fetch(game).items():
                if supported_handicap(key):
                    prices.setdefault(key, (price, book))
        except (OSError, EOFError, ValueError, TypeError, KeyError):
            continue
    return prices


def report(game, forecast_data, *, on_pick=None, on_candidates=None):
    from sports_analysis.journals.bet_trial import Pick, recommendation_lines

    m, t, ms, ts = (forecast_data[k] for k in ("margin", "total", "margin_sigma", "total_sigma"))
    try:
        prices = match_prices(game)
    except (OSError, ValueError, TypeError, KeyError):
        prices = {}
    if not game.available():
        return "Предматчевый прогноз на этот матч недоступен."
    weights = {key: pair for key in ("H", "A", *prices)
               if (pair := market_probability(key, m, t, ms, ts)) is not None}
    probabilities = {key: pair[0] for key, pair in weights.items()}
    quotes = [(key, price, book, "") for key, (price, book) in prices.items()]
    rows = market_candidates(probabilities, quotes, DEFAULT_MIN_EV, weights)
    picks = sorted((Pick(**row) for row in rows), key=lambda pick: pick_priority(pick.probability, pick.odds),
                   reverse=True)
    if on_candidates is not None and prices:
        on_candidates(picks)
    if on_pick is not None and picks:
        on_pick(picks[0])
    lines = [f"<b>{escape(game.title())}</b>", "НБА · полный матч с овертаймом", "",
             "<b>🎯 Рекомендованные ставки</b>"]
    lines.extend(recommendation_lines(picks) or
                 ["Нет подходящей ставки." if prices else "Предматчевые котировки недоступны."])
    lines.extend(("", "<b>Прогноз модели</b>",
                  f"П1 {probabilities['H']:.1%} · П2 {probabilities['A']:.1%}",
                  f"Ожидаемый счёт {(t+m)/2:.1f} — {(t-m)/2:.1f} · тотал {t:.1f}",
                  "", "<b>Последние пять игр</b>",
                  *(escape(text) for text in forecast_data["form"]),
                  f"Последний результат в истории · {forecast_data['latest']} (дата США)"))
    if game.neutral:
        lines.append("Нейтральная площадка · преимущество хозяев исключено.")
    if prices:
        lines.extend(("", "<b>Котировки</b>"))
        for key, (price, book) in prices.items():
            if key in probabilities:
                win, loss = weights[key]
                ev = win * (price - 1) - loss
                display = f"{market_label(key)} · {price:.2f} · модель {win:.1%} · EV {ev:+.1%} · {book}"
                if 1 - win - loss > .001:
                    display += f" · возврат {1-win-loss:.1%}"
                lines.append(escape(display))
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", type=Path, required=True, help="Каталог CSV BoxScore Lab")
    train_model(parser.parse_args().train)
