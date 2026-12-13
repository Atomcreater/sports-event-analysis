"""Проспективная проверка отбора 1X2 АПЛ по линии «Лиги Ставок»."""
import argparse
import json
import math
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from sports_analysis.paths import PROJECT_ROOT
from sports_analysis.football import epl
from sports_analysis.common import selection
from sports_analysis.football.clubs import club_key

ROOT = PROJECT_ROOT
DB = ROOT / "data" / "prematch-trial.sqlite3"
MSK = ZoneInfo("Europe/Moscow")
LONDON = ZoneInfo("Europe/London")
BOOK = "Лига Ставок"
POLICIES = {
    "EV 0% · макс. вероятность": (0, False),
    "EV 3% · макс. вероятность": (.03, False),
    "EV 5% · макс. вероятность": (.05, False),
    "EV 5% · макс. EV": (.05, True),
}


def snapshot(game, observed_at, line, forecast):
    remaining = game.start - observed_at
    if not timedelta(minutes=25) <= remaining <= timedelta(minutes=30):
        raise ValueError("Снимок принимается за 25–30 минут до начала матча.")
    if game.league != "epl" or game.status != "STATUS_SCHEDULED":
        raise ValueError("Для теста нужен предстоящий матч АПЛ.")
    row = {
        "id": game.id, "kickoff": game.start.isoformat(), "captured_at": observed_at.isoformat(),
        "home": game.home, "away": game.away, "book": BOOK, "market": "1X2", "minutes": 90,
    }
    if line is None:
        return row | {"status": "линия отсутствует"}
    if (line["book"] != BOOK or line["market"] != "1X2" or line["minutes"] != 90
            or datetime.fromisoformat(line["kickoff"]) != game.start
            or club_key(line["home"]) != club_key(game.home)
            or club_key(line["away"]) != club_key(game.away)):
        raise ValueError("Линия должна совпадать по букмекеру, матчу, периоду и рынку.")
    stamp = datetime.fromisoformat(line["updated_at"])
    if stamp.utcoffset() is None or not timedelta(0) <= observed_at - stamp <= timedelta(minutes=5):
        raise ValueError("Нужно время обновления у поставщика с часовым поясом и возрастом до 5 минут.")
    prices = line["prices"]
    if not isinstance(prices, dict) or prices.keys() != epl.LABELS.keys() or not all(
        type(price) in (int, float) and math.isfinite(price) and price > 1 for price in prices.values()
    ):
        raise ValueError("Нужны три десятичных коэффициента H, D, A больше 1.")

    row.update(updated_at=stamp.isoformat(), prices=prices)
    if not forecast or "rates" not in forecast:
        return row | {"status": "нет прогноза"}
    rates = forecast["rates"]
    values = epl.probabilities(*rates)
    p = {key: values[key] for key in epl.LABELS}
    quotes = [(key, prices[key], BOOK, stamp) for key in epl.LABELS
              if key != "D" or not epl.balanced_match(*rates)]
    decisions = {}
    for label, (threshold, max_ev) in POLICIES.items():
        candidates = epl.market_candidates(p, quotes, threshold)
        if max_ev:
            ranking = lambda pick: (pick["expected_value"], pick["probability"], float(pick["odds"]))
        else:
            ranking = lambda pick: epl.pick_priority(pick["probability"], pick["odds"])
        decisions[label] = max(candidates, key=ranking, default=None)
    return row | {"status": "линия и прогноз", "probabilities": p, "decisions": decisions}


def save(path, row):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS snapshots (
            fixture TEXT PRIMARY KEY, payload TEXT NOT NULL
        )""")
        # A first accepted observation fixes the sample for this kickoff.
        return db.execute("""
            INSERT INTO snapshots VALUES (?, ?) ON CONFLICT(fixture) DO NOTHING
        """, (f"{row['id']}/{row['kickoff']}", json.dumps(row, ensure_ascii=False))).rowcount == 1


def report(path):
    if not path.is_file():
        return "Снимков предматчевого теста пока нет."
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = [json.loads(payload) for (payload,) in db.execute("SELECT payload FROM snapshots")]
    results = {(m.day, club_key(m.home), club_key(m.away)): selection.result(m)
               for m in epl.load(ROOT / "data")}
    counts = Counter(row["status"] for row in rows)
    lines = [f"Снимков {len(rows)} · " + " · ".join(f"{key} {count}" for key, count in counts.items())]
    ready = [row for row in rows if row["status"] == "линия и прогноз"]
    for label in POLICIES:
        chosen = [row for row in ready if row["decisions"][label] is not None]
        profit, settled = Decimal(0), 0
        for row in chosen:
            day = datetime.fromisoformat(row["kickoff"]).astimezone(LONDON).date()
            result = results.get((day, club_key(row["home"]), club_key(row["away"])))
            if result is None:
                continue
            pick = row["decisions"][label]
            settled += 1
            profit += Decimal(str(row["prices"][pick["key"]])) - 1 if pick["key"] == result else -1
        roi = f" · ROI {profit / settled:+.2%}" if settled else ""
        lines.append(f"{label} · выбор {len(chosen)}/{len(ready)} · рассчитано {settled}{roi}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DB)
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("report", help="сравнить стратегии по локальному архиву результатов")
    capture = modes.add_parser("capture", help="сохранить снимок линии из JSON в stdin")
    capture.add_argument("day", type=date.fromisoformat, help="дата матча по МСК")
    capture.add_argument("match_id", help="идентификатор матча в расписании ESPN")
    args = parser.parse_args()
    if args.mode == "report":
        print(report(args.db))
        return

    from sports_analysis.telegram.telegram_bot import football_forecast, schedule

    try:
        line = json.load(sys.stdin)
        games = [game for game in schedule("epl", args.day) if game.id == args.match_id]
        if len(games) != 1:
            raise ValueError("Матч не найден в расписании АПЛ на выбранную дату.")
        game = games[0]
        observed_at = datetime.now(MSK)
        row = snapshot(game, observed_at, line, None)
        if line is not None:
            # The decision must still be available before the end of the observation window.
            try:
                forecast = football_forecast(game)
            except (OSError, ValueError, subprocess.SubprocessError):
                forecast = None
            completed_at = datetime.now(MSK)
            row = snapshot(game, completed_at, line, forecast)
        print(f"Снимок сохранён · {row['status']}" if save(args.db, row) else "Снимок матча уже сохранён.")
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(2, f"Снимок не сохранён · {error}\n")


if __name__ == "__main__":
    main()
