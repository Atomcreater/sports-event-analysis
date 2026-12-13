"""Локальная проверка калибровки и сравнение моделей на одинаковых матчах."""
import argparse
import csv
import gzip
import io
import json
from collections import defaultdict
from pathlib import Path
from statistics import fmean
from zipfile import ZipFile

from sports_analysis.football import epl
from sports_analysis.football import match_context
from sports_analysis.hockey import nhl
from sports_analysis.common import selection
from sports_analysis.backtests.epl_outcome_backtest import ROOT, replay, week_interval

BINS = (0, .15, .30, .45, .55, .65, .75, .85, 1)


def calibration(rows):
    for lo, hi in zip(BINS, BINS[1:]):
        group = [(p, y) for p, y in rows if lo <= p < hi or hi == 1 and p == 1]
        if group:
            p, y = zip(*group)
            print(f"| {lo:.0%}–{hi:.0%} | {len(group)} | {fmean(p):.1%} | {fmean(y):.1%} |")


def table(title, rows):
    print(f"\n**{title}**\n\n| Диапазон | n | Средний прогноз | Частота |\n|---|---:|---:|---:|")
    calibration(rows)


def scores(rows):
    return (fmean(epl.logloss(p[y]) for p, y in rows),
            fmean(sum((v - (key == y)) ** 2 for key, v in p.items()) for p, y in rows))


def rolling_check(label, seasons):
    """Estimate a damped bias from completed prior dates, then score future rows."""
    history = []
    for season, rows in sorted(seasons.items()):
        by_day = defaultdict(list)
        for day, probability, actual in rows:
            by_day[day].append((probability, actual))
        base, adjusted = [], []
        for day, group in sorted(by_day.items()):
            if len(history) >= 100:
                delta = fmean(history[-300:]) / 2
                for p, y in group:
                    q = min(.999, max(.001, p + delta))
                    base.append((p - y) ** 2)
                    adjusted.append((q - y) ** 2)
            history.extend(y - p for p, y in group)
        if base:
            print(f"{label} · {season} · {len(base)} матчей · "
                  f"Brier {fmean(base):.5f} → {fmean(adjusted):.5f}")


def football(matches):
    model = json.loads((ROOT / "context-model.json").read_text())
    archive = match_context.read_archive(ROOT / "data/fpl-context.json.gz")
    years = defaultdict(list)
    for match, home, away in replay(matches, model, archive):
        years[match.season].append((match, epl.probabilities(home, away), epl.balanced_match(home, away)))
    print("## АПЛ · калибровка и сравнение с рынком")
    for season, games in sorted(years.items()):
        print(f"\n### {season}/{(season + 1) % 100:02d} · {len(games)} матчей")
        for keys, label, quotes, actual in (
            (tuple(epl.LABELS), "1X2", lambda m: m.odds_1x2, selection.result),
            (("total_over_2.5", "total_under_2.5"), "Тотал 2,5", lambda m: m.odds_total,
             lambda m: "total_over_2.5" if m.hg + m.ag >= 3 else "total_under_2.5"),
        ):
            rows = [(m, {k: p[k] for k in keys}, balanced, actual(m), quotes(m)) for m, p, balanced in games]
            for k in keys:
                table(f"{label} · {epl.market_label(k)}", [(p[k], y == k) for _, p, _, y, _ in rows])
            paired = [row for row in rows if row[-1]]
            if not paired:
                continue
            print(f"\n{label} · одинаковая выборка с архивными ценами {len(paired)} из {len(rows)}.")
            print("\n| Вероятности | Log loss | Brier | Отобрано | ROI по архивной цене |\n|---|---:|---:|---:|---:|")
            losses, selected = {}, []
            for name in ("Модель", "Рынок без маржи", "Смесь 50/50"):
                forecasts, picks = [], []
                for m, own, balanced, y, prices in paired:
                    market = dict(zip(keys, epl.no_vig(prices)))
                    p = own if name == "Модель" else market if name == "Рынок без маржи" else {
                        k: (own[k] + market[k]) / 2 for k in keys}
                    forecasts.append((p, y))
                    candidates = epl.market_candidates(
                        p, [(k, price, "", "") for k, price in zip(keys, prices) if k != "D" or not balanced],
                        epl.DEFAULT_MIN_EV)
                    if candidates:
                        pick = max(candidates, key=lambda x: epl.pick_priority(x["probability"], x["odds"]))
                        picks.append((pick["probability"], pick["key"] == y,
                                      prices[keys.index(pick["key"])]))
                loss, brier = scores(forecasts)
                losses[name] = [epl.logloss(p[y]) for p, y in forecasts]
                roi = f"{fmean(price - 1 if y else -1 for _, y, price in picks):+.1%}" if picks else "—"
                print(f"| {name} | {loss:.5f} | {brier:.5f} | {len(picks)}/{len(paired)} | {roi} |")
                if name == "Модель":
                    selected = [(p, y) for p, y, _ in picks]
            print()
            for variant in ("Рынок без маржи", "Смесь 50/50"):
                week_interval([(m,) for m, *_ in paired], losses["Модель"], losses[variant], variant)
                print()
            if selected:
                table(f"{label} · отобранные моделью внутри этого рынка", selected)

    print("\n## АПЛ · гипотеза о ничьих при разнице ожидаемых голов до 0,25\n")
    adjustment = None
    for season, games in sorted(years.items()):
        print(f"\n**Сезон {season}/{(season + 1) % 100:02d}**\n")
        for flag, label in ((True, "Равные"), (False, "Остальные")):
            group = [(p["D"], m.hg == m.ag) for m, p, equal in games if equal == flag]
            if not group:
                continue
            probabilities, actual = zip(*group)
            mean, observed = fmean(probabilities), fmean(actual)
            print(f"- {label} · {sum(actual)}/{len(group)} ничьих ({observed:.1%}), прогноз {mean:.1%}.")
            if flag and adjustment is not None:
                amended = [min(.999, max(.001, p + adjustment)) for p in probabilities]
                def loss(probs):
                    return fmean(epl.logloss(p if y else 1 - p) for p, y in zip(probs, actual))
                print(f"  Поправка с предыдущего сезона {adjustment:+.1%}. Log loss ничьей "
                      f"{loss(probabilities):.5f} → {loss(amended):.5f}.")
            if flag:
                adjustment = observed - mean
    print("\n## Проверочный прогон скользящей поправки\n")
    rolling_check("АПЛ · ТБ 2,5", {
        season: [(m.day, p["total_over_2.5"], m.hg + m.ag >= 3) for m, p, _ in games]
        for season, games in years.items()
    })


def empty_net_goals(path, year):
    counts = defaultdict(lambda: [0, 0])
    with ZipFile(path) as archive, archive.open(archive.namelist()[0]) as stream:
        for shot in csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig")):
            game = year * 1_000_000 + int(shot["game_id"])
            score = counts[game]
            if shot["goal"] == "1" and shot["shotOnEmptyNet"] == "1" and int(shot["period"]) <= 3:
                score[0 if shot["team"] == "HOME" else 1] += 1
    return counts


def hockey(shot_dir):
    print("\n## НХЛ · форы за 60 минут и голы в пустые ворота")
    previous = []
    correction = None
    calibration_rows = defaultdict(list)
    for path in sorted((ROOT / "data/nhl-results").glob("*.json.gz")):
        year = int(path.name[:4])
        with gzip.open(path, "rt") as source:
            data = json.load(source)
        regular = [row for row in data["data"] if row["gameType"] == 2]
        current = nhl.parse_results({"data": regular})
        if not previous:
            previous = current
            continue
        shot_path = shot_dir / f"hockey-shots-{year}.zip"
        nets = empty_net_goals(shot_path, year) if shot_path.is_file() else {}
        ids = {(row["easternStartTime"], row["homeTeamId"], row["visitingTeamId"]): row["id"]
               for row in regular}
        markets = defaultdict(list)
        weaker = []
        flips = defaultdict(int)
        for game in sorted(current, key=lambda g: g.start):
            try:
                h, a = nhl.goal_rates(game, previous + current)
            except ValueError:
                continue
            _, _, home_minus, away_minus = nhl.probabilities(h, a)
            away_minus = nhl.calibrated_away_margin(h, a, away_minus)
            hg, ag = game.score
            for key, p, y in (("Гости +1,5", 1 - home_minus, hg - ag < 2),
                              ("Хозяева −1,5", home_minus, hg - ag >= 2),
                              ("Хозяева +1,5", 1 - away_minus, ag - hg < 2),
                              ("Гости −1,5", away_minus, ag - hg >= 2)):
                markets[key].append((p, y))
            if a >= h:
                continue
            y = hg - ag < 2
            weaker.append((1 - home_minus, y))
            calibration_rows[year].append((game.start.date(), 1 - home_minus, y))
            key = (game.start.astimezone(nhl.EASTERN).strftime("%Y-%m-%dT%H:%M:%S"), game.home_id, game.away_id)
            game_id = ids.get(key)
            if game_id in nets:
                home_empty, away_empty = nets[game_id]
                without = hg - home_empty - (ag - away_empty) < 2
                flips["matched"] += 1
                flips["loss"] += not y and without
                flips["win"] += y and not without
        previous = current
        print(f"\n### {year}/{(year + 1) % 100:02d} · регулярный сезон")
        for label, rows in markets.items():
            table(label, rows)
        if weaker:
            p, y = zip(*weaker)
            print(f"\nГости с меньшей предматчевой интенсивностью · {len(weaker)} матчей. "
                  f"Фора +1,5 · прогноз {fmean(p):.1%}, факт {fmean(y):.1%}.")
            if correction is not None:
                adjusted = [min(.999, max(.001, x + correction)) for x in p]
                print(f"\nПоправка из предыдущего сезона {correction:+.1%}. "
                      f"Brier {fmean((x-v)**2 for x,v in weaker):.5f} → "
                      f"{fmean((x-v)**2 for x,v in zip(adjusted,y)):.5f}.")
            correction = fmean(y) - fmean(p)
        print(f"\nСопоставлено с журналом бросков {flips['matched']}/{len(weaker)}. "
              f"Голы в пустые ворота изменили проход форы: в проигрыш {flips['loss']}, в выигрыш {flips['win']}. "
              "Это пересчёт счёта по записанным событиям; альтернативный ход игры неизвестен.")
    print("\n## Проверочный прогон скользящей поправки НХЛ\n")
    rolling_check("НХЛ · фора гостей +1,5", calibration_rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shot-dir", type=Path, required=True)
    args = parser.parse_args()
    print("# Проверка аналитики модели\n\n"
          "Исторический повтор по локальным архивам. Для футбола использованы прошлые даты и "
          "архивные средние коэффициенты без подтверждения времени снимка и доступности цены. "
          "ROI иллюстративный, с фиксированной суммой на выбор. Каждый рынок оценивается отдельно, "
          "поэтому ставки из разных таблиц нельзя складывать как портфель бота. "
          "Рынок без маржи служит ориентиром качества вероятностей: из тех же цен он не может "
          "получить положительный EV при неотрицательной марже. "
          "Для НХЛ проверены форы рабочей базовой модели за 60 минут. Для встречной пары "
          "«хозяева +1,5 / гости −1,5» воспроизведена фиксированная действующая поправка; "
          "её эффект на тех же исторических данных отдельно не проверяется. "
          "Исторических котировок форы в этих архивах нет, поэтому отбор по цене и ROI не рассчитаны.")
    football(epl.load(ROOT / "data"))
    hockey(args.shot_dir)


if __name__ == "__main__":
    main()
