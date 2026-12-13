"""Measure API-Football pre-match odds coverage for an EPL matchday."""

import argparse
from collections import Counter
from datetime import date
import json
import math
import os
import re
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from sports_analysis.paths import PROJECT_ROOT

MARKETS = ("ИТБ", "ОБЗ", "угловые", "жёлтые карточки", "карточки без уточнения")


def market_kind(name):
    name = " ".join(name.casefold().replace("-", " ").split())
    if "both teams" in name and "score" in name and "half" not in name:
        return "ОБЗ"
    if any(word in name for word in ("half", "race", "handicap", "first", "last", "exact")):
        return None
    if "corner" in name and not any(word in name for word in ("home", "away", "team")):
        return "угловые"
    if ("card" in name or "booking" in name) and not any(word in name for word in ("home", "away", "team", "red")):
        return "жёлтые карточки" if "yellow" in name and "points" not in name else "карточки без уточнения"
    if re.fullmatch(r"(?:total goals? (?:home|away)(?: team)?|(?:home|away)(?: team)? total goals?)", name):
        return "ИТБ"
    return None


def offered_markets(event):
    for book in event["bookmakers"]:
        for market in book["bets"]:
            name = market["name"]
            kind = market_kind(name)
            if not kind:
                continue
            for value in market["values"]:
                label = str(value["value"]).strip().casefold()
                try:
                    price = float(value["odd"])
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(price) or price <= 1:
                    continue
                expected = (label in {"yes", "no"} if kind == "ОБЗ" else
                            re.fullmatch(r"(?:over|under) +\d+(?:[.,]\d+)?", label))
                if expected and (kind != "ИТБ" or label.startswith("over ")):
                    yield kind, name
                    break


def get(endpoint, key, **params):
    request = Request(f"https://v3.football.api-sports.io/{endpoint}?{urlencode(params)}",
                      headers={"x-apisports-key": key})
    with urlopen(request, timeout=15) as response:
        payload = json.load(response)
    if payload["errors"]:
        errors = payload["errors"]
        details = "ответ с ошибкой"
        if isinstance(errors, dict):
            details = ", ".join(f"{name}: {message}" for name, message in errors.items())
            details = details.replace(key, "[ключ скрыт]")
        raise ValueError(f"{endpoint}: {details}")
    return payload


def coverage(day, key):
    params = {"league": 39, "season": day.year - (day.month < 7), "date": day.isoformat()}
    fixtures = get("fixtures", key, **params)["response"]
    scheduled = {row["fixture"]["id"] for row in fixtures
                 if row["fixture"]["status"]["short"] in {"NS", "TBD"}}
    if not scheduled:
        print(f"{day:%d.%m.%Y} — предстоящих матчей АПЛ на эту дату нет.")
        return
    events = []
    page = 1
    while True:
        payload = get("odds", key, **params, page=page)
        events.extend(payload["response"])
        if page >= payload["paging"]["total"]:
            break
        page += 1
    flagged = {fixture: set() for fixture in scheduled}
    names = {kind: set() for kind in MARKETS}
    for event in events:
        fixture = event["fixture"]["id"]
        if fixture in flagged:
            for kind, name in offered_markets(event):
                flagged[fixture].add(kind)
                names[kind].add(name)
    counts = Counter(kind for kinds in flagged.values() for kind in kinds)
    print(f"{day:%d.%m.%Y} | запросов {page + 1} | предстоящих матчей {len(scheduled)}")
    for kind in MARKETS:
        print(f"{kind} | {counts[kind]}/{len(scheduled)} | {', '.join(sorted(names[kind])) or '—'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("date", type=date.fromisoformat, help="Дата АПЛ в формате ГГГГ-ММ-ДД")
    args = parser.parse_args()
    key = os.getenv("API_SPORTS_KEY")
    config = PROJECT_ROOT / ".env"
    if not key and config.is_file():
        for line in config.read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition("=")
            if name.strip() == "API_SPORTS_KEY":
                key = value.strip().strip("'\042")
                break
    if not key:
        parser.exit(2, "API_SPORTS_KEY отсутствует в окружении и .env проекта. Запросы не отправлены.\n")
    try:
        coverage(args.date, key)
    except (URLError, ValueError, KeyError) as error:
        parser.exit(1, f"Проверка API-Football завершилась ошибкой: {error}\n")


if __name__ == "__main__":
    main()
