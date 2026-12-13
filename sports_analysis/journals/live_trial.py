"""Журнал решений лайв-модели и ручной импорт снимков рынка 1X2 НХЛ."""
import argparse
import hashlib
import json
import math
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.football import epl

DB = PROJECT_ROOT / "data" / "live-trial.sqlite3"
MAX_AGE = timedelta(seconds=60)


def record(game, *, observed, model, phase, clock, score, minutes, quotes, decision, reason,
           outcomes=None, path=DB):
    context = {
        "league": game.league, "match_id": str(game.id), "title": game.title(),
        "kickoff": game.start.isoformat(), "model": model, "phase": phase, "clock": clock,
        "score": score, "minutes": minutes, "quotes": quotes, "decision": decision, "reason": reason,
        "thresholds": {"odds": epl.MIN_RECOMMENDED_ODDS, "probability": epl.MIN_RECOMMENDED_PROBABILITY,
                       "ev": epl.DEFAULT_MIN_EV},
    }
    if outcomes is not None:
        context["outcomes"] = outcomes
    encoded = json.dumps(context, ensure_ascii=False, sort_keys=True, allow_nan=False)
    ident = hashlib.sha256(encoded.encode()).hexdigest()
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS live_snapshots (
            id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, payload TEXT NOT NULL
        )""")
        db.execute("INSERT OR IGNORE INTO live_snapshots VALUES (?, ?, ?)",
                   (ident, observed.astimezone(timezone.utc).isoformat(), encoded))
    return ident


def timed_prices(quotes, probabilities, settlement):
    result = []
    for key, price, book, updated in quotes:
        if key not in probabilities:
            continue
        p = probabilities[key]
        wins, losses = settlement.get(key, (p, 1 - p))
        result.append({"market": key, "odds": price, "book": book, "updated_at": updated.isoformat(),
                       "probability": p, "ev": wins * (price - 1) - losses})
    return result


def aware_stamp(raw):
    stamp = datetime.fromisoformat(raw)
    if stamp.utcoffset() is None:
        raise ValueError("У времени снимка и обновления нужен часовой пояс.")
    return stamp


def minimum_odds(probability):
    if probability < epl.MIN_RECOMMENDED_PROBABILITY:
        return None
    needed = (1 + Decimal(str(epl.DEFAULT_MIN_EV))) / Decimal(str(probability))
    return max(epl.MIN_RECOMMENDED_ODDS, float(needed.quantize(Decimal(".01"), rounding=ROUND_CEILING)))


def nhl_board(game, state):
    if str(state.get("id")) != str(game.id) or state.get("gameState") not in {"LIVE", "CRIT"}:
        return None
    period = state["periodDescriptor"]["number"]
    clock = state["clock"]["secondsRemaining"]
    if period not in (1, 2, 3) or type(clock) is not int or not 0 <= clock <= 1200 or (period, clock) == (3, 0):
        return None
    return period, clock, [state["homeTeam"]["score"], state["awayTeam"]["score"]]


def nhl_outcomes(score, period, seconds_left, rates):
    fraction = ((3 - period) * 1200 + seconds_left) / 3600
    probabilities = dict.fromkeys(epl.LABELS, 0.0)
    for h, hp in enumerate(epl.distribution(rates[0] * fraction), start=score[0]):
        for a, ap in enumerate(epl.distribution(rates[1] * fraction), start=score[1]):
            probabilities["H" if h > a else "A" if h < a else "D"] += hp * ap
    return {key: {"probability": p, "minimum_odds": minimum_odds(p)} for key, p in probabilities.items()}


def nhl_quotes(outcomes, prices, book, updated):
    return [{"market": key, "book": book, "odds": price, "updated_at": updated, **outcomes[key],
             "ev": outcomes[key]["probability"] * price - 1} for key, price in prices.items()]


def nhl_pick(quotes):
    eligible = [q for q in quotes if q["updated_at"] and q["minimum_odds"] is not None
                and q["odds"] >= q["minimum_odds"]]
    return max(eligible, key=lambda q: epl.pick_priority(q["probability"], q["odds"]), default=None)


def checked_nhl_prices(game, period, clock, score, now, *, path=DB):
    if not path.is_file():
        return None
    cutoff = (now - MAX_AGE).astimezone(timezone.utc).isoformat()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        rows = db.execute("""
            SELECT payload FROM live_snapshots
            WHERE observed_at >= ? AND json_extract(payload, '$.league') = 'nhl'
                AND json_extract(payload, '$.match_id') = ?
                AND json_extract(payload, '$.reason') LIKE 'ручн%'
            ORDER BY observed_at DESC
        """, (cutoff, str(game.id))).fetchall()
    for (payload,) in rows:
        row = json.loads(payload)
        if (row["phase"] != str(period) or row["score"] != score
                or abs(row["clock"] - clock) > MAX_AGE.total_seconds()):
            continue
        quotes = row["quotes"]
        if not quotes or any(not q["updated_at"] for q in quotes):
            continue
        stamp = aware_stamp(quotes[0]["updated_at"])
        if (game.start <= stamp <= now and now - stamp <= MAX_AGE
                and {q["market"] for q in quotes} == epl.LABELS.keys()):
            return {q["market"]: q["odds"] for q in quotes}, quotes[0]["book"], stamp.isoformat()
    return None


def nhl_snapshot(game, game_state, line, rates, now):
    if (str(line["match_id"]) != str(game.id) or str(game_state["id"]) != str(game.id)
            or line["minutes"] != 60 or line["market"] != "1X2"
            or (board := nhl_board(game, game_state)) is None):
        raise ValueError("Нужен снимок того же идущего матча НХЛ, рынок 1X2 за 60 минут.")
    book = line["book"].strip()
    if not book:
        raise ValueError("Укажи букмекера.")
    observed = aware_stamp(line["observed_at"])
    updated = aware_stamp(line["updated_at"]) if line.get("updated_at") else None
    if not game.start <= observed <= now or now - observed > MAX_AGE:
        raise ValueError("Снимок должен быть сделан после старта и не более 60 секунд назад.")
    if updated is not None and (updated < game.start or not 0 <= (observed - updated).total_seconds() <= 60):
        raise ValueError("Цена обновлена до старта, имеет неверное время или устарела.")
    period, clock, score = board
    seen_clock = line["seconds_remaining"]
    if (line["period"] != period or line["score"] != score
            or type(seen_clock) is not int or not 0 <= seen_clock <= 1200
            or abs(seen_clock - clock) > 60):
        raise ValueError("Счёт, период или время на снимке расходятся с официальным табло НХЛ.")
    prices = line["prices"]
    if prices.keys() != epl.LABELS.keys() or not all(
        type(price) in (float, int) and math.isfinite(price) and price > 1 for price in prices.values()
    ):
        raise ValueError("Нужны три десятичных коэффициента H, D, A больше 1.")

    outcomes = nhl_outcomes(score, period, seen_clock, rates)
    quotes = nhl_quotes(outcomes, prices, book, updated.isoformat() if updated else None)
    pick = nhl_pick(quotes)
    reason = "ручной снимок · время обновления неизвестно" if updated is None else "ручная проверка"
    return dict(observed=observed, model="nhl-poisson-remaining-v1", phase=str(period), clock=seen_clock,
                score=score, minutes=60, quotes=quotes, decision=pick, reason=reason, outcomes=outcomes)


def nhl_rates(game):
    from sports_analysis.hockey import nhl

    season = game.season // 10000
    history = nhl.season_results(nhl.season_id(season - 1), 0) + nhl.season_results(
        game.season, int(time.monotonic() // 300))
    return nhl.goal_rates(game, history)


def nhl_state(game):
    from sports_analysis.football.match_context import download

    return json.loads(download(f"https://api-web.nhle.com/v1/gamecenter/{game.id}/boxscore"))


def import_nhl(line):
    from sports_analysis.hockey import nhl

    observed = aware_stamp(line["observed_at"]).astimezone(nhl.MSK)
    games = nhl.daily_games(observed.date(), int(time.monotonic() // 90), True)
    game = next((game for game in games if game.id == str(line["match_id"])), None)
    if game is None:
        raise ValueError("Матч не найден в расписании НХЛ.")
    rates = nhl_rates(game)
    state = nhl_state(game)
    return game, nhl_snapshot(game, state, line, rates, datetime.now(nhl.MSK))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DB)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("nhl-capture", help="проверить и записать JSON-снимок из stdin")
    actions.add_parser("latest", help="показать пять последних записей журнала")
    args = parser.parse_args()
    if args.action == "nhl-capture":
        try:
            game, context = import_nhl(json.load(sys.stdin))
            record(game, path=args.db, **context)
            print(json.dumps(context, ensure_ascii=False, default=str))
        except (OSError, ValueError, TypeError, KeyError) as error:
            parser.exit(2, f"Снимок не принят: {error}\n")
    elif not args.db.is_file():
        print("Лайв-снимков пока нет.")
    else:
        with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT observed_at, payload FROM live_snapshots ORDER BY rowid DESC LIMIT 5")
            for seen, payload in rows:
                print(json.dumps(json.loads(payload) | {"observed_at": seen}, ensure_ascii=False))


if __name__ == "__main__":
    main()
