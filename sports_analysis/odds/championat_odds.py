"""Предматчевые котировки 1X2 из публичной таблицы РПЛ «Чемпионата»."""
import json
import math
import re
import time
from datetime import datetime
from functools import lru_cache
from html import unescape
from zoneinfo import ZoneInfo

from sports_analysis.football.clubs import club_key
from sports_analysis.football.match_context import download

URL = "https://www.championat.com/football/_russiapl.html"
MSK = ZoneInfo("Europe/Moscow")
ROWS = re.compile(r'<tr\b[^>]*class="stat-results__row"[^>]*data-played="0"[^>]*>(.*?)</tr>', re.S)
RATES = re.compile(r'<script\b[^>]*class="js-results-table-rates-data"[^>]*>(.*?)</script>', re.S)
NAMES = re.compile(r'<span class="table-item__name">([^<]+)</span>')
DATE = re.compile(r'(\d{2}\.\d{2}\.\d{4})\s*(?:&nbsp;\s*)?(\d{2}:\d{2})')


def prices_from_html(html, game):
    teams = [club_key(game.home), club_key(game.away)]
    matches = []
    for row in ROWS.findall(html):
        date = DATE.search(row)
        rates = RATES.search(row)
        names = [club_key(unescape(name).strip()) for name in NAMES.findall(row)]
        if not date or not rates or names != teams:
            continue
        start = datetime.strptime(" ".join(date.groups()), "%d.%m.%Y %H:%M").replace(tzinfo=MSK)
        if start != game.start:
            continue
        try:
            offer = json.loads(rates[1])["RU"]
            prices = {key: float(offer[side]) for key, side in (("H", "f"), ("D", "d"), ("A", "s"))}
        except (ValueError, KeyError, TypeError):
            return {}
        if any(not math.isfinite(price) or price <= 1 for price in prices.values()):
            return {}
        matches.append(prices)
    return matches[0] if len(matches) == 1 else {}


@lru_cache(maxsize=2)
def league_page(bucket):
    return download(URL).decode("utf-8")


def football_prices(game):
    if not game.available():
        return {}
    prices = prices_from_html(league_page(int(time.monotonic() // 90)), game)
    return prices if game.available() else {}
