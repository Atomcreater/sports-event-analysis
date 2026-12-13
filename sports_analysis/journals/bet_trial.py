"""Журнал фактически поставленных сумм и расчёт рынков по результатам матчей."""
import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from html import escape
from textwrap import wrap
from zoneinfo import ZoneInfo

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.football.clubs import club_key
from sports_analysis.football.competitions import ESPN_LEAGUES, espn_scoreboard
from sports_analysis.football.epl import LABELS, live_result, market_label, total_line
from sports_analysis.football.match_context import download

MSK = ZoneInfo("Europe/Moscow")
START = date(2026, 12, 1)
END = START + timedelta(days=13)
SQLITE_MAX = 2**63 - 1
DB = PROJECT_ROOT / "data" / "bet-trial.sqlite3"
PERIOD = "1–14 декабря 2026 · МСК"
REVIEW_PROGRESS = {
    "Перенесён": "Сверить купон · матч перенесён",
    "Отменён": "Сверить купон · матч отменён",
    "Ждёт расчёта": "Сверить купон · не хватает данных для расчёта",
}
OPEN_TITLE = "Ставки в игре"
NO_OPEN_BETS = "Подтверждённых ставок на предстоящие или идущие матчи пока нет."
TITLE = "Статистика теста"


@dataclass(frozen=True)
class Pick:
    key: str
    label: str
    odds: str
    probability: float
    expected_value: float | None = None


def recommendation_lines(picks):
    lines = []
    for number, pick in enumerate(picks, start=1):
        odds = pick.odds.replace(".", ",")
        chance = f"{pick.probability:.1%}".replace(".", ",")
        edge = f" · EV {pick.expected_value:+.1%}".replace(".", ",") if pick.expected_value is not None else ""
        lines.append(f"{number}. {escape(pick.label)} · кэф {odds} · вероятность модели {chance}{edge}")
    return lines


@dataclass(frozen=True)
class Result:
    home: int
    away: int
    half1: int | None = None
    corners: int | None = None
    yellow: int | None = None
    shots: tuple[int, int] | None = None
    red_minutes: tuple[str, ...] = ()
    goal_minutes: tuple[str, ...] = ()
    regulation: tuple[int, int] | None = None


@contextmanager
def journal(path=DB):
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""
            CREATE TABLE IF NOT EXISTS bets (
                id INTEGER PRIMARY KEY,
                chat INTEGER NOT NULL, owner INTEGER NOT NULL, league TEXT NOT NULL,
                match_id TEXT NOT NULL, kickoff TEXT NOT NULL, title TEXT NOT NULL,
                market TEXT NOT NULL, label TEXT NOT NULL, recommended_odds TEXT NOT NULL,
                probability REAL NOT NULL, offered TEXT NOT NULL,
                placed TEXT, odds TEXT, stake INTEGER, stake_cents INTEGER, profit_cents INTEGER,
                outcome TEXT, analysis TEXT
            )
        """)
        columns = db.execute("PRAGMA table_info(bets)").fetchall()
        if not any(column["name"] == "stake_cents" for column in columns):
            db.execute("BEGIN IMMEDIATE")
            columns = db.execute("PRAGMA table_info(bets)").fetchall()
            if not any(column["name"] == "stake_cents" for column in columns):
                db.execute("ALTER TABLE bets ADD COLUMN stake_cents INTEGER")
        db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS one_bet_per_match_market
            ON bets(chat, owner, league, match_id, market) WHERE placed IS NOT NULL
        """)
        db.execute("DROP INDEX IF EXISTS one_bet_per_match")
        db.execute("""
            CREATE TABLE IF NOT EXISTS expresses (
                id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, owner INTEGER NOT NULL,
                signature TEXT NOT NULL, offered TEXT NOT NULL, kickoff TEXT NOT NULL,
                odds TEXT NOT NULL, stake_cents INTEGER NOT NULL, legs TEXT NOT NULL,
                excluded_count INTEGER NOT NULL DEFAULT 0,
                placed TEXT, profit_cents INTEGER, outcome TEXT, analysis TEXT
            )
        """)
        columns = db.execute("PRAGMA table_info(expresses)").fetchall()
        if not any(column["name"] == "excluded_count" for column in columns):
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            columns = db.execute("PRAGMA table_info(expresses)").fetchall()
            if not any(column["name"] == "excluded_count" for column in columns):
                db.execute("ALTER TABLE expresses ADD COLUMN excluded_count INTEGER NOT NULL DEFAULT 0")
        db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS one_express_per_combo
            ON expresses(chat, owner, signature) WHERE placed IS NOT NULL
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS express_legs (
                id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, owner INTEGER NOT NULL,
                league TEXT NOT NULL, match_id TEXT NOT NULL, kickoff TEXT NOT NULL,
                title TEXT NOT NULL, market TEXT NOT NULL, label TEXT NOT NULL,
                odds TEXT, odds_reference INTEGER NOT NULL DEFAULT 0, probability REAL,
                recorded TEXT NOT NULL, outcome TEXT, analysis TEXT,
                UNIQUE (chat, owner, league, match_id)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS coupon_legs (
                id INTEGER PRIMARY KEY, express_id INTEGER NOT NULL,
                chat INTEGER NOT NULL, owner INTEGER NOT NULL,
                league TEXT NOT NULL, match_id TEXT NOT NULL, kickoff TEXT NOT NULL,
                title TEXT NOT NULL, market TEXT NOT NULL, label TEXT NOT NULL,
                odds TEXT, odds_reference INTEGER NOT NULL DEFAULT 0, probability REAL,
                recorded TEXT NOT NULL, outcome TEXT, analysis TEXT,
                UNIQUE (express_id, league, match_id, market)
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS coupon_legs_journal ON coupon_legs(chat, owner)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS winrate_inclusions (
                kind TEXT NOT NULL CHECK (kind IN ('forecast', 'express')),
                entry_id INTEGER NOT NULL,
                PRIMARY KEY (kind, entry_id)
            )
        """)
        yield db


RECEIPT_ONLY = -1.0  # SQLite's legacy probability column is NOT NULL.


def remember(chat, owner, game, pick, now, path=DB, *, from_receipt=False):
    if not START <= now.date() <= END or (not from_receipt and now >= game.start):
        return None
    with journal(path) as db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        previous = db.execute("""
            SELECT id FROM bets WHERE chat=? AND owner=? AND league=? AND match_id=?
            AND kickoff=? AND market=? AND recommended_odds=? AND probability=? ORDER BY id DESC LIMIT 1
        """, (chat, owner, game.league, game.id, game.start.isoformat(),
              pick.key, pick.odds, pick.probability)).fetchone()
        if previous is not None:
            return previous["id"]
        row = db.execute("""
            INSERT INTO bets(chat, owner, league, match_id, kickoff, title,
                             market, label, recommended_odds, probability, offered)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (chat, owner, game.league, game.id, game.start.isoformat(), game.title(),
              pick.key, pick.label, pick.odds, pick.probability, now.isoformat()))
        return row.lastrowid


def format_stake(cents):
    return f"{Decimal(cents) / 100:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def recorded_stake(row):
    if row["stake_cents"] is not None:
        return row["stake_cents"]
    stake = dict(row).get("stake")
    return stake * 100 if stake is not None else 10_000


def estimated_profit(row):
    odds = Decimal(row["odds"])
    multiplier = {"win": odds - 1, "loss": -1, "push": 0,
                  "half_win": (odds - 1) / 2, "half_loss": Decimal("-0.5")}[row["outcome"]]
    cents = Decimal(recorded_stake(row)) * multiplier
    return int(cents.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def confirm(chat, owner, bet_id, now, entered_odds=None, path=DB, *, amount=None, from_receipt=False):
    with journal(path) as db:
        row = db.execute("SELECT * FROM bets WHERE id=? AND chat=? AND owner=?",
                         (bet_id, chat, owner)).fetchone()
        if row is None:
            return "Запись прогноза не найдена."
        if row["placed"]:
            return (f"Ставка №{bet_id} уже записана · {format_stake(recorded_stake(row))} ₽ "
                    f"· коэффициент {row['odds']}.")
        if not START <= now.date() <= END or (not from_receipt and now >= datetime.fromisoformat(row["kickoff"])):
            return "Запись закрыта. Ставки учитываются с 1 по 14 декабря и до начала матча."
        if amount is None:
            return f"Пришли купон или укажи свои коэффициент и сумму. Пример: /stake {bet_id} 1.65 365"
        if not re.fullmatch(r"[0-9]{1,17}(?:[.,][0-9]{1,2})?", amount) or Decimal(amount.replace(",", ".")) <= 0:
            return f"Укажи положительную сумму в рублях, до двух знаков после запятой. Пример: /stake {bet_id} 1.65 365"
        cents = int(Decimal(amount.replace(",", ".")) * 100)
        odds = row["recommended_odds"] if entered_odds is None else entered_odds.replace(",", ".")
        if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,3})?", odds) or Decimal(odds) <= 1:
            return f"Укажи фактический коэффициент больше 1. Пример: /stake {bet_id} 1.65 365"
        if max(cents, cents * (Decimal(odds) - 1)) > SQLITE_MAX:
            return "Сумма или возможная прибыль слишком велика для журнала."
        try:
            update = db.execute("""
                UPDATE bets SET placed=?, odds=?, stake_cents=?, outcome=NULL, profit_cents=NULL, analysis=NULL
                WHERE id=? AND placed IS NULL
            """, (now.isoformat(), odds, cents, bet_id))
        except sqlite3.IntegrityError:
            return "На этот исход уже записана ставка."
        if update.rowcount == 0:
            return f"Ставка №{bet_id} уже записана."
        return (f"Записал ставку №{bet_id} · {format_stake(cents)} ₽ · коэффициент {odds}\n"
                f"{row['title']}\n{row['label']}")


def remember_express(chat, owner, legs, odds, stake, now, path=DB, *, excluded_count=0):
    cents = int(stake * 100)
    if not 0 < cents <= SQLITE_MAX or cents * (odds - 1) > SQLITE_MAX:
        raise ValueError("Сумма или возможная прибыль слишком велика для журнала.")
    kickoff = min(datetime.fromisoformat(leg["kickoff"]) for leg in legs)
    signature = json.dumps(sorted(
        (leg["league"], leg["match_id"], total_line(leg["market"]) or leg["market"]) for leg in legs
    ))
    if excluded_count:
        signature = "filtered:" + signature
    with journal(path) as db:
        return db.execute("""
            INSERT INTO expresses(chat, owner, signature, offered, kickoff, odds, stake_cents, legs, excluded_count)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (chat, owner, signature, now.isoformat(), kickoff.isoformat(), format(odds, "f"),
              cents, json.dumps(legs, ensure_ascii=False), excluded_count)).lastrowid


def add_express_leg(db, chat, owner, leg, recorded, *, confirmed=False):
    mode = "OR REPLACE" if confirmed else "OR IGNORE"
    return db.execute(f"""
        INSERT {mode} INTO express_legs(chat, owner, league, match_id, kickoff, title,
                                        market, label, odds, odds_reference, probability, recorded, outcome)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (chat, owner, leg["league"], leg["match_id"], leg["kickoff"], leg["title"],
          leg["market"], leg.get("label") or market_label(leg["market"]),
          leg.get("odds"), int(leg.get("odds_reference", False)), leg.get("probability"),
          recorded, leg.get("outcome"))).rowcount


def save_coupon_legs(db, coupon, legacy):
    added = 0
    for leg in json.loads(coupon["legs"]):
        symbol = total_line(leg["market"]) or leg["market"]
        previous = legacy.get((*match_key(leg), symbol), {})
        added += db.execute("""
            INSERT INTO coupon_legs
                (express_id, chat, owner, league, match_id, kickoff, title, market,
                 label, odds, odds_reference, probability, recorded, outcome, analysis)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(express_id, league, match_id, market) DO NOTHING
        """, (coupon["id"], coupon["chat"], coupon["owner"], leg["league"], leg["match_id"],
              leg["kickoff"], leg["title"], leg["market"],
              leg.get("label") or market_label(leg["market"]), leg.get("odds"),
              int(leg.get("odds_reference", False)), leg.get("probability"), coupon["placed"],
              leg.get("outcome") or previous.get("outcome"), previous.get("analysis"))).rowcount
    return added


def confirm_express(chat, owner, ident, now, path=DB, *, from_receipt=False):
    with journal(path) as db:
        row = db.execute("SELECT * FROM expresses WHERE id=? AND chat=? AND owner=?",
                         (ident, chat, owner)).fetchone()
        if row is None:
            return "Экспресс не найден."
        if row["placed"]:
            return f"Экспресс №{ident} уже записан."
        if not START <= now.date() <= END or (not from_receipt and now >= datetime.fromisoformat(row["kickoff"])):
            return "Запись экспресса закрыта после начала первого матча."
        try:
            update = db.execute("UPDATE expresses SET placed=? WHERE id=? AND placed IS NULL",
                                (now.isoformat(), ident))
        except sqlite3.IntegrityError:
            return "Экспресс с такими исходами уже записан."
        if update.rowcount == 0:
            return f"Экспресс №{ident} уже записан."
        added = save_coupon_legs(db, dict(row) | {"placed": now.isoformat()}, {})
        return f"Экспресс №{ident} подтверждён. Исходов в таблице: {added}."


def settle(market, odds, stake, result):
    home, away = result.home, result.away
    if market == "nba_reg_H":
        if result.regulation is None:
            return None
        home, away = result.regulation
        market = "H"
    if market in LABELS:
        actual = "H" if home > away else "A" if home < away else "D"
        legs, observed = (1 if market == actual else -1,), None
    elif market in {"btts_yes", "btts_no"}:
        both = home > 0 and away > 0
        legs, observed = (1 if both == (market == "btts_yes") else -1,), None
    else:
        side, direction, quarters = total_line(market)
        measured = {
            "total": home + away, "home": home, "away": away, "half1": result.half1,
            "half2": None if result.half1 is None else home + away - result.half1,
            "corners": result.corners, "yellow": result.yellow,
            "handicap": home - away if direction == "home" else away - home,
        }
        observed = measured[side]
        if observed is None:
            return None
        lines = (quarters - 1, quarters + 1) if quarters % 2 else (quarters,)
        if side == "handicap":
            legs = tuple(4 * observed + line for line in lines)
        else:
            sign = 1 if direction == "over" else -1
            legs = tuple(sign * (4 * observed - line) for line in lines)

    wins, losses = sum(leg > 0 for leg in legs), sum(leg < 0 for leg in legs)
    outcome = {
        (1, 0, 1): "win", (0, 1, 1): "loss", (0, 0, 1): "push",
        (2, 0, 2): "win", (0, 2, 2): "loss",
        (1, 0, 2): "half_win", (0, 1, 2): "half_loss",
    }[wins, losses, len(legs)]
    profit = Decimal(stake * 100) * (wins * (Decimal(odds) - 1) - losses) / len(legs)
    return int(profit.quantize(Decimal("1"), rounding=ROUND_HALF_UP)), outcome, observed


def football_result(event, league=None):
    comp = event["competitions"][0]
    state = comp["status"]["type"]["name"]
    match = None
    if state == "STATUS_FULL_TIME":
        names = [side["team"]["displayName"] for side in comp["competitors"]]
        match = live_result(event, MSK, {club_key(name): name for name in names})
    elif state not in {"STATUS_FINAL_AET", "STATUS_FINAL_PEN"}:
        return None

    details = comp.get("details", [])
    goals = [entry for entry in details if entry.get("scoringPlay") and not entry.get("shootout")]
    minutes = [entry.get("clock", {}).get("displayValue", "") for entry in goals]
    numbered = [re.match(r"(\d+)", minute) for minute in minutes]
    if match is None:
        teams = {side["homeAway"]: side for side in comp["competitors"]}
        ids = [teams[side]["id"] for side in ("home", "away")]
        scored = [entry.get("team", {}).get("id") for entry in goals]
        full = tuple(int(teams[side]["score"]) for side in ("home", "away"))
        if (len(goals) != sum(full) or not all(numbered)
                or tuple(scored.count(team) for team in ids) != full):
            return None
        regulation = [team for team, minute in zip(scored, numbered) if int(minute[1]) <= 90]
        score = tuple(regulation.count(team) for team in ids)
        return Result(*score, half1=sum(int(minute[1]) <= 45 for minute in numbered),
                      goal_minutes=tuple(value for value, minute in zip(minutes, numbered) if int(minute[1]) <= 90))

    shots = (match.hs, match.ass)
    red_minutes = tuple(entry["clock"]["displayValue"] for entry in details
                        if entry.get("redCard") and entry.get("clock", {}).get("displayValue"))
    yellow, corners = match.yellow_cards, match.corners
    if league is not None:
        try:
            url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{ESPN_LEAGUES[league]}/summary?event={event['id']}"
            boxscore = json.loads(download(url)).get("boxscore", {}).get("teams", [])
            stats = [{entry["name"]: entry.get("displayValue") for entry in team["statistics"]}
                     for team in boxscore]
            for key in ("yellowCards", "wonCorners"):
                values = [stat.get(key) for stat in stats]
                if len(values) == 2 and all(str(value).isdigit() for value in values):
                    if key == "yellowCards":
                        yellow = sum(map(int, values))
                    else:
                        corners = sum(map(int, values))
        except (OSError, KeyError, ValueError, TypeError):
            pass
    return Result(match.hg, match.ag, match.first_half_goals, corners, yellow,
                  shots if None not in shots else None, red_minutes,
                  tuple(minutes) if len(minutes) == match.hg + match.ag and all(numbered) else ())


def nhl_result(payload):
    if payload.get("gameState") not in {"FINAL", "OFF"}:
        return None
    period = payload.get("gameOutcome", {}).get("lastPeriodType")
    home, away = payload["homeTeam"], payload["awayTeam"]
    hg, ag = home["score"], away["score"]
    if period in {"OT", "SO"} and abs(hg - ag) == 1:
        return Result(min(hg, ag), min(hg, ag))
    if period == "REG":
        shots = home.get("sog"), away.get("sog")
        return Result(hg, ag, shots=shots if None not in shots else None)
    return None


def khl_shots(url):
    try:
        html = download(url).decode("utf-8")
    except (OSError, UnicodeError):
        return None
    row = re.search(
        r'<div class="stat-graph__value _left">\s*<strong>(\d+)</strong>[^<]*</div>\s*'
        r'<div class="stat-graph__title">Броски в створ</div>\s*'
        r'<div class="stat-graph__value _right">[^<]*<strong>(\d+)</strong>',
        html,
    )
    return tuple(map(int, row.groups())) if row else None


def match_key(row):
    return row["league"], row["match_id"]


def finished(parser, *args):
    try:
        result = parser(*args)
    except (OSError, KeyError, TypeError, IndexError, ValueError):
        result = None
    return "Ждёт расчёта", result


def match_update(row, now):
    league, match_id = match_key(row)
    kickoff = datetime.fromisoformat(row["kickoff"]).astimezone(MSK)
    if kickoff > now:
        return "Предстоит", None
    day = kickoff.date()
    if league == "nhl":
        raw = download(f"https://api-web.nhle.com/v1/gamecenter/{match_id}/boxscore")
        payload = json.loads(raw)
        schedule_state = payload.get("gameScheduleState")
        if schedule_state in {"PPD", "CNCL"}:
            return ("Перенесён" if schedule_state == "PPD" else "Отменён"), None
        state = payload.get("gameState")
        if state in {"FINAL", "OFF"}:
            return finished(nhl_result, payload)
        if state in {"LIVE", "CRIT"}:
            return "Идёт", None
        if state in {"FUT", "PRE"}:
            return "Предстоит", None
    elif league == "nba":
        from sports_analysis.basketball import nba

        base_day = kickoff.astimezone(nba.EASTERN).date()
        for source_day in (base_day, base_day - timedelta(days=1), base_day + timedelta(days=1)):
            for event in nba.scoreboard(source_day, int(now.timestamp() // 90)):
                if str(event["id"]) != match_id:
                    continue
                game = nba.parse_game(event)
                if game is None:
                    return "Статус уточняется", None
                if game.status in {"STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_CANCELLED"}:
                    return ("Перенесён" if game.status == "STATUS_POSTPONED" else "Отменён"), None
                if game.score is not None:
                    return "Ждёт расчёта", Result(*game.score, regulation=nba.regulation_score(event, game.score))
                if game.status == "STATUS_IN_PROGRESS":
                    return "Идёт", None
                return ("Предстоит" if game.available() else "Ожидает финала"), None
    elif league == "khl":
        from sports_analysis.hockey import khl

        game = next((game for games in khl.season_calendars(day)
                     for game in games if game.id == match_id), None)
        if game and game.status == "STATUS_FINAL":
            if game.score is None:
                return "Ждёт расчёта", None
            shots = khl_shots(game.url) if game.url and game.score[0] != game.score[1] else None
            return "Ждёт расчёта", Result(*game.score, shots=shots)
        if game and game.start > now:
            return "Предстоит", None
        if game:
            return "Ожидает финала", None
    else:
        for source_day in (day - timedelta(days=1), day, day + timedelta(days=1)):
            events = json.loads(download(espn_scoreboard(league, source_day)))["events"]
            for event in events:
                if event["id"] != match_id:
                    continue
                state = event["competitions"][0]["status"]["type"]
                if state["name"] in {"STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_CANCELLED"}:
                    return ("Перенесён" if state["name"] == "STATUS_POSTPONED" else "Отменён"), None
                if state.get("completed") or state["name"] in {"STATUS_FULL_TIME", "STATUS_FINAL_AET", "STATUS_FINAL_PEN"}:
                    return finished(football_result, event, league)
                if state.get("state") == "in":
                    return "Идёт", None
                if state.get("state") == "pre":
                    return "Предстоит", None
                return "Статус уточняется", None
    return "Статус уточняется", None


def match_updates(rows, now):
    fixtures = {match_key(row): row for row in rows}

    def check(row):
        try:
            return match_update(row, now)
        except (OSError, KeyError, TypeError, IndexError, ValueError):
            return "Статус уточняется", None

    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(zip(fixtures, pool.map(check, fixtures.values())))


def explain(row, result, observed):
    market = row["market"]
    measure = {"nba": "очки с учётом овертайма", "nhl": "шайбы за 60 минут",
               "khl": "шайбы за 60 минут"}.get(row["league"], "голы за 90 минут")
    facts = [f"Счёт {result.home}:{result.away} ({measure})."]
    if row["league"] == "nba":
        if market.startswith("total_") and observed is not None:
            facts.append(f"Итоговый тотал — {observed}.")
        if market.startswith("handicap_") and observed is not None:
            facts.append(f"Разница для выбранной команды до форы {observed:+d}.")
        return " ".join(facts)
    if result.shots:
        facts.append(f"Броски в створ {result.shots[0]}:{result.shots[1]}."
                     if row["league"] in {"nhl", "khl"} else
                     f"Удары в створ {result.shots[0]}:{result.shots[1]}.")
    if result.goal_minutes:
        facts.append("Минуты голов — " + ", ".join(result.goal_minutes) + ".")
    if result.red_minutes:
        facts.append("Минуты удалений — " + ", ".join(result.red_minutes) + ".")
    if market in LABELS or market.startswith("handicap_"):
        if observed is not None:
            facts.append(f"Разница для выбранной команды {observed:+d} до применения форы.")
        hypothesis = ("Проверить, помогает ли учитывать форму соперников и составы в футболе."
                      if row["league"] not in {"nhl", "khl"} else
                      "Проверить на истории, улучшает ли прогноз поправка на отдых и силу соперника.")
    elif market.startswith("btts_"):
        facts.append("Обе команды забили." if result.home and result.away else
                     "Как минимум одна команда не забила.")
        hypothesis = "Проверить, насколько хорошо модель оценивает вероятность матча без голов у одной из команд."
    else:
        actual = {"half1": "Голов в первом тайме", "half2": "Голов во втором тайме",
                  "home": "Голов хозяев", "away": "Голов гостей", "total": "Итоговый тотал",
                  "yellow": "Жёлтых карточек", "corners": "Угловых"}
        side, _, _ = total_line(market)
        facts.append(f"{actual[side]} — {observed}.")
        hypothesis = {
            "yellow": "Проверить, улучшает ли прогноз поправка на судью.",
            "corners": "Проверить, помогает ли поправка на стиль атаки команд.",
            "half1": "Проверить, как модель оценивает темп команд до перерыва.",
            "half2": "Проверить, улучшает ли прогноз учёт темпа команд после перерыва.",
        }.get(side, "Проверить на истории калибровку этой линии и вес недавней результативности.")
    return " ".join(facts) + "\nГипотеза для проверки. " + hypothesis


def refresh(rows, updates, path=DB):
    due = [row for row in rows if row["outcome"] is None]

    def check(row):
        try:
            result = updates[match_key(row)][1]
            stake = Decimal(recorded_stake(row)) / 100
            odds = row["odds"] or row["recommended_odds"]
            values = settle(row["market"], odds, stake, result) if result else None
        except (OSError, KeyError, TypeError, IndexError, ValueError):
            return None
        if values is None:
            return None
        profit, outcome, observed = values
        notes = explain(row, result, observed) if profit < 0 else None
        return profit, outcome, notes, row["id"], row["placed"]

    if due:
        checked = [item for row in due if (item := check(row)) is not None]
        with journal(path) as db:
            db.executemany("""
                UPDATE bets SET profit_cents=?, outcome=?, analysis=?
                WHERE id=? AND outcome IS NULL AND placed IS ?
            """, checked)


def refresh_expresses(rows, updates, path=DB):
    def check(row):
        legs = json.loads(row["legs"])
        outcomes, notes = [], []
        factor = Decimal(1)
        for leg in legs:
            try:
                result = updates[match_key(leg)][1]
                values = settle(leg["market"], leg["odds"], 1, result) if result is not None else None
            except (OSError, KeyError, TypeError, IndexError, ValueError):
                continue
            if values is None:
                continue
            _, outcome, observed = values
            outcomes.append(outcome)
            odds = Decimal(leg["odds"])
            factor *= {"win": odds, "loss": 0, "push": 1,
                       "half_win": (1 + odds) / 2, "half_loss": Decimal("0.5")}[outcome]
            if outcome in {"loss", "half_loss"}:
                notes.append(leg["title"] + "\n" + explain(leg, result, observed))
        if "loss" in outcomes:
            return -row["stake_cents"], "loss", "\n\n".join(notes), row["id"]
        if len(outcomes) != len(legs):
            return None
        if all(outcome == "win" for outcome in outcomes):
            factor = Decimal(row["odds"])
        profit = int((Decimal(row["stake_cents"]) * (factor - 1))
                     .quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        outcome = "win" if profit > 0 else "loss" if profit < 0 else "push"
        return profit, outcome, "\n\n".join(notes) or None, row["id"]

    due = [row for row in rows if row["outcome"] is None]
    if due:
        checked = [item for row in due if (item := check(row)) is not None]
        with journal(path) as db:
            db.executemany("""
                UPDATE expresses SET profit_cents=?, outcome=?, analysis=?
                WHERE id=? AND outcome IS NULL
            """, checked)


def refresh_legs(rows, updates, path=DB, *, legacy=False):
    due = [row for row in rows if row["outcome"] is None]

    def check(row):
        try:
            result = updates[match_key(row)][1]
            values = settle(row["market"], "2", 1, result) if result else None
        except (OSError, KeyError, TypeError, IndexError, ValueError):
            return None
        if values is None:
            return None
        _, outcome, observed = values
        notes = explain(row, result, observed) if outcome in {"loss", "half_loss"} else None
        return outcome, notes, row["id"]

    if due:
        checked = [item for row in due if (item := check(row)) is not None]
        with journal(path) as db:
            table = "express_legs" if legacy else "coupon_legs"
            db.executemany(f"UPDATE {table} SET outcome=?, analysis=? WHERE id=? AND outcome IS NULL",
                           checked)


def winrate(rows):
    wins, decisions = 0, 0
    for row in rows:
        outcome = row["outcome"]
        won = outcome in {"win", "half_win"}
        wins += won
        decisions += won or outcome in {"loss", "half_loss"}
    if not decisions:
        return "пока нет рассчитанных исходов"
    rate = (f"{Decimal(wins) * 100 / decisions:.1f}%").replace(".", ",")
    return f"{rate} ({wins} из {decisions})"


def table_messages(rows, *, active=False):
    header = ("Начало МСК   Сумма      Кэф" if active else
              f"{'Дата':5} {'Сумма':>8} {'Кэф':>6} {'Итог':>5} {'+/− ₽':>8}")
    separator = "─" * len(header)
    table_header = header + "\n" + separator
    blocks, body = [], table_header
    labels = {"win": "В", "loss": "П", "push": "ВЗ", "half_win": "½В", "half_loss": "½П", None: "…"}
    for row in rows:
        day = datetime.fromisoformat(row["kickoff"])
        is_leg = row.get("express_leg") or row.get("forecast_only")
        amount = "—" if is_leg else format_stake(recorded_stake(row))
        odds = row["odds"].replace(".", ",") if row["odds"] is not None else "—"
        if row.get("odds_reference"):
            odds += "*"
        result = labels[row["outcome"]]
        cents = row.get("profit_cents")
        money = "—" if cents is None else f"{Decimal(cents) / 100:+.2f}".replace(".", ",")
        first = (f"{day:%d.%m %H:%M} {amount:>7} {odds:>8}" if active else
                 f"{day:%d.%m} {amount:>8} {odds:>6} {result:>5} {money:>8}")
        match = row["title"].partition(" · ")[2] or row["title"]
        number = "" if is_leg else f"№{row['id']} "
        market = display_market(row)
        if row["probability"] is not None and row["probability"] != RECEIPT_ONLY:
            market += f" · модель {row['probability']:.1%}"
        detail = [number + match, market]
        if row.get("progress"):
            detail.append(row["progress"])
        lines = [first]
        for line in detail:
            lines.extend(wrap(line, width=len(header), break_long_words=False))
        block = "\n".join(lines + [separator])
        if len(escape(body + "\n" + block)) > 3400:
            blocks.append(f"<pre>{escape(body)}</pre>")
            body = table_header
        body += "\n" + block
    if rows:
        blocks.append(f"<pre>{escape(body)}</pre>")
    return blocks


def display_market(row):
    if row.get("forecast_only"):
        return f"{row['label']} · условный прогноз"
    if row.get("express_leg"):
        coupon = row.get("express_id")
        return f"{row['label']} · экспресс №{coupon}" if coupon else f"{row['label']} · архивный исход"
    return row["label"]


@dataclass(frozen=True)
class StatisticsView:
    rows: list
    report: str
    notes: list
    rate: str
    profit_cents: int = 0

    @property
    def profit_summary(self):
        amount = Decimal(self.profit_cents) / 100
        formatted = f"{amount:+.2f}" if amount else "0.00"
        return f"Прибыль по подтверждённым купонам · {formatted.replace('.', ',')} ₽"

    def groups(self):
        active, history = [], []
        for row in self.rows:
            if row["outcome"] is not None:
                history.append(row)
            elif (not row.get("forecast_only") and
                  (not row.get("express_leg") or row.get("coupon_pending"))):
                active.append(row)
        return active, history

    def history_fixtures(self, history):
        recorded = {match_key(row) for row in self.rows
                    if not row.get("forecast_only") and (row.get("placed") or row.get("express_id"))}
        fixtures = {}
        for row in sorted(history, key=lambda row: row["kickoff"], reverse=True):
            key = match_key(row)
            if not row.get("forecast_only") or key not in recorded:
                fixtures.setdefault(key, []).append(row)
        return list(fixtures.values())

    def recent_history(self, history):
        return [row for rows in self.history_fixtures(history)[:5] for row in rows]

    def history_pages(self):
        _, history = self.groups()
        fixtures = self.history_fixtures(history)
        pages = []
        for start in range(0, len(fixtures), 5):
            rows = [row for group in fixtures[start:start + 5] for row in group]
            pages.extend(table_messages(rows))
        return pages

    def summary_message(self):
        return escape(f"Винрейт теста · {self.rate}") + f"\n<b>{self.profit_summary}</b>"

    def details_pages(self):
        pages, current = [], ""
        for section in [*self.report.split("\n\n"), *self.notes]:
            chunks = wrap(section, width=500, replace_whitespace=False, drop_whitespace=False)
            for chunk in chunks:
                body = escape(chunk)
                combined = f"{current}\n\n{body}" if current else body
                if len(combined) > 3400:
                    pages.append(current)
                    current = body
                else:
                    current = combined
        if current:
            pages.append(current)
        return pages

    def plain_messages(self):
        active, history = self.groups()
        history = self.recent_history(history)
        messages = [f"<b>{OPEN_TITLE}</b>"]
        messages.extend(table_messages(active, active=True) if active else [NO_OPEN_BETS])
        if history:
            messages.append("<b>История · последние 5 матчей</b>")
        messages.extend(table_messages(history))
        if history:
            messages.append("В — выигрыш, П — проигрыш, ВЗ — возврат, ½ — частичный исход, … — ожидает.")
        messages.append(self.summary_message())
        return messages

    def rich_messages(self):
        active, history = self.groups()
        history = self.recent_history(history)
        outcomes = {"win": "Выигрыш", "loss": "Проигрыш", "push": "Возврат",
                    "half_win": "Полувыигрыш", "half_loss": "Полупроигрыш"}
        pages = []
        page_size = 12
        for rows, is_active in ((active, True), (history, False)):
            headers = (("Начало МСК", "Матч", "Ставка", "Кэф", "Статус", "Сумма") if is_active else
                       ("Дата", "Матч", "Ставка", "Кэф", "Итог", "Прибыль"))
            header = [{"text": title, "is_header": True} for title in headers]
            for start in range(0, len(rows), page_size):
                cells = [header]
                for row in rows[start:start + page_size]:
                    day = datetime.fromisoformat(row["kickoff"]).astimezone(MSK)
                    match = row["title"].partition(" · ")[2] or row["title"]
                    odds = row["odds"].replace(".", ",") if row["odds"] is not None else "—"
                    if row.get("odds_reference"):
                        odds += "*"
                    cents = row.get("profit_cents")
                    if is_active:
                        day_text = f"{day:%d.%m %H:%M}"
                        state = row["progress"]
                        money = "—" if row.get("express_leg") else f"{format_stake(recorded_stake(row))} ₽"
                    else:
                        day_text = f"{day:%d.%m}"
                        state = outcomes.get(row["outcome"], row.get("progress", "Ждёт расчёта"))
                        money = "—" if cents is None else f"{Decimal(cents) / 100:+.2f} ₽".replace(".", ",")
                    values = (day_text, match, display_market(row), odds, state, money)
                    cells.append([{"text": value, "align": "right" if i in (3, 5) else "left"}
                                  for i, value in enumerate(values)])
                page = []
                if start == 0:
                    title = OPEN_TITLE if is_active else "История · последние 5 матчей"
                    page.append({"type": "heading", "text": title, "size": 4})
                page.append({"type": "table", "cells": cells, "is_striped": True,
                             "is_bordered": True, "is_compact": True})
                pages.append(page)
        if not active:
            empty = [{"type": "heading", "text": OPEN_TITLE, "size": 4},
                     {"type": "paragraph", "text": NO_OPEN_BETS}]
            if pages:
                pages[0][:0] = empty
            else:
                pages.append(empty)
        return pages


def statistics(chat, owner, now, path=DB, *, league_names=None):
    return statistics_view(chat, owner, now, path, league_names=league_names).plain_messages()


def pending_journals(now, path=DB):
    timestamp = now.astimezone(MSK).isoformat()
    with journal(path) as db:
        return db.execute("""
            SELECT chat, owner FROM bets
            WHERE outcome IS NULL AND kickoff <= ? AND (placed IS NOT NULL OR (
                probability >= 0 AND offered < kickoff AND NOT EXISTS (
                    SELECT 1 FROM bets earlier
                    WHERE earlier.chat=bets.chat AND earlier.owner=bets.owner AND earlier.league=bets.league
                        AND earlier.match_id=bets.match_id AND earlier.kickoff=bets.kickoff
                        AND earlier.probability >= 0 AND earlier.offered < earlier.kickoff
                        AND (earlier.offered, earlier.id) < (bets.offered, bets.id)
                )
            ))
            UNION SELECT chat, owner FROM express_legs
            WHERE outcome IS NULL AND kickoff <= ?
            UNION SELECT chat, owner FROM coupon_legs
            WHERE outcome IS NULL AND kickoff <= ?
            UNION SELECT chat, owner FROM expresses
            WHERE placed IS NOT NULL AND outcome IS NULL AND excluded_count=0 AND kickoff <= ?
        """, (timestamp, timestamp, timestamp, timestamp)).fetchall()


def finances(rows):
    settled = [row for row in rows if row["outcome"] is not None]
    return (len(settled), sum(map(recorded_stake, settled)),
            sum(row["profit_cents"] if row["profit_cents"] is not None else estimated_profit(row)
                for row in settled))


def financial_line(label, rows):
    count, turnover, profit = finances(rows)
    if not turnover:
        return f"{label} · рассчитано {count} из {len(rows)}"
    roi = f"{Decimal(profit) * 100 / turnover:+.2f}%".replace(".", ",")
    money = f"{Decimal(profit) / 100:+.2f}".replace(".", ",")
    return (f"{label} · рассчитано {count} из {len(rows)}\n"
            f"Прибыль {money} ₽ · оборот {format_stake(turnover)} ₽ · ROI {roi}")


def statistics_view(chat, owner, now, path=DB, *, league_names=None):
    journal_args = chat, owner
    express_query = "SELECT * FROM expresses WHERE chat=? AND owner=? AND placed IS NOT NULL ORDER BY id"
    legacy_query = "SELECT * FROM express_legs WHERE chat=? AND owner=?"
    leg_query = "SELECT * FROM coupon_legs WHERE chat=? AND owner=? ORDER BY express_id, id"
    bet_query = """
        SELECT * FROM bets WHERE chat=? AND owner=? AND
            (placed IS NOT NULL OR (probability >= 0 AND offered < kickoff))
        ORDER BY offered, id
    """

    def split_bets(db):
        singles, forecasts = [], {}
        for row in db.execute(bet_query, journal_args):
            if row["placed"] is not None:
                singles.append(dict(row))
            if row["probability"] >= 0 and row["offered"] < row["kickoff"]:
                forecasts.setdefault((*match_key(row), row["kickoff"]), dict(row))
        return singles, list(forecasts.values())

    def leg_key(row):
        return *match_key(row), total_line(row["market"]) or row["market"]

    with journal(path) as db:
        singles, forecasts = split_bets(db)
        expresses = [row for row in db.execute(express_query, journal_args) if not row["excluded_count"]]
        legacy = {leg_key(row): dict(row) for row in db.execute(legacy_query, journal_args)}
        for coupon in expresses:
            save_coupon_legs(db, coupon, legacy)
        legs = db.execute(leg_query, journal_args).fetchall()

    pending = {
        row["id"]: row for row in (*singles, *forecasts) if row["outcome"] is None
    }
    updates = match_updates(
        list(pending.values()) + [leg for leg in (*legs, *legacy.values()) if leg["outcome"] is None]
        + [leg for coupon in expresses if coupon["outcome"] is None for leg in json.loads(coupon["legs"])], now)
    refresh(pending.values(), updates, path)
    refresh_expresses(expresses, updates, path)
    refresh_legs(legs, updates, path)
    refresh_legs(legacy.values(), updates, path, legacy=True)

    with journal(path) as db:
        singles, forecasts = split_bets(db)
        expresses = [dict(row) | {"league": "express"} for row in db.execute(express_query, journal_args)
                     if not row["excluded_count"]]
        legs = [dict(row) | {"express_leg": True} for row in db.execute(leg_query, journal_args)]
        seen = {leg_key(row) for row in (*singles, *legs)}
        archive = [dict(row) | {"express_leg": True} for row in db.execute(legacy_query, journal_args)
                   if leg_key(row) not in seen]
        extra_winrate = {(row["kind"], row["entry_id"])
                         for row in db.execute("SELECT kind, entry_id FROM winrate_inclusions")}

    confirmed, restored, winrate_rows = [], [], []
    for row in singles:
        if row["stake_cents"] is None and row["stake"] is None:
            restored.append(row)
            row["label"] += " · сумма оценочная"
        else:
            confirmed.append(row)
            winrate_rows.append(row)
        if row["outcome"] is not None and row["profit_cents"] is None:
            row["profit_cents"] = estimated_profit(row)
    restored_ids = set()
    for row in expresses:
        if any(leg.get("odds_reference") for leg in json.loads(row["legs"])):
            restored.append(row)
            restored_ids.add(row["id"])
        else:
            confirmed.append(row)
    winrate_rows.extend(row for row in legs if row["express_id"] not in restored_ids
                        or ("express", row["express_id"]) in extra_winrate)
    pending_coupons = {row["id"] for row in expresses if row["outcome"] is None}
    for row in legs:
        row["coupon_pending"] = row["express_id"] in pending_coupons
        if row["express_id"] in restored_ids:
            row["label"] += " · восстановлен"
    for row in forecasts:
        row.update(forecast_only=True, odds_reference=True, odds=row["recommended_odds"],
                   stake=None, stake_cents=10_000, profit_cents=None)
        if row["outcome"] is not None:
            row["profit_cents"] = estimated_profit(row)
        if row["placed"] is None and ("forecast", row["id"]) in extra_winrate:
            winrate_rows.append(row)

    rows = sorted([*singles, *legs, *archive, *forecasts], key=lambda row: row["kickoff"])
    review = []
    for row in rows:
        if row["outcome"] is None:
            default = "Предстоит" if datetime.fromisoformat(row["kickoff"]) > now else "Статус уточняется"
            row["progress"] = updates.get(match_key(row), (default, None))[0]
            if not row.get("forecast_only") and row["progress"] in REVIEW_PROGRESS:
                row["progress"] = REVIEW_PROGRESS[row["progress"]]
                review.append(row)

    _, _, profit = finances(confirmed)
    report = [f"Статистика · {PERIOD}", financial_line("Подтверждённые купоны", confirmed),
              financial_line("Условный тест по 100 ₽ · первый сохранённый прогноз на матч", forecasts),
              financial_line("Восстановленные оценки", restored)]
    if restored_ids:
        report.append("Экспрессы с оценочной ценой · " + ", ".join(f"№{ident}" for ident in sorted(restored_ids)))
        report.append("Винрейт исходов восстановленных экспрессов · "
                      + winrate(row for row in legs if row["express_id"] in restored_ids))
    if review:
        report.append(f"Требуется сверка с букмекером · исходов {len(review)}")
    open_expresses = [f"№{row['id']} · {format_stake(recorded_stake(row))} ₽"
                      for row in confirmed if row["league"] == "express" and row["outcome"] is None]
    if open_expresses:
        report.append("Открытые экспрессы · " + " / ".join(open_expresses))
    if confirmed:
        names = (league_names or {}) | {"express": "Экспрессы"}
        report.append("\n".join(financial_line(names.get(league, league),
                                               [row for row in confirmed if row["league"] == league])
                                for league in dict.fromkeys(row["league"] for row in confirmed)))
    if legs:
        report.append("В винрейте каждый рассчитанный исход подтверждённого экспресса учитывается отдельно. "
                      "Прибыль считается один раз по купону.")
    if any(row.get("odds_reference") for row in rows):
        report.append("* Коэффициент из сохранённого прогноза.")
    if not rows:
        report.append("Пришли фото купона или используй команду /stake из предматчевого прогноза.")
    notes = []
    for row in rows:
        if row["analysis"]:
            note = f"{row['title']} · разбор\n{row['analysis']}"
            notes.extend(note[i:i + 900] for i in range(0, len(note), 900))
    return StatisticsView(rows, "\n\n".join(report), notes, winrate(winrate_rows), profit)
