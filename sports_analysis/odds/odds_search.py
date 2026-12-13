"""Read-only search for indexed bookmaker quotes, separate from the live feed."""
from html import escape, unescape
import json
import os
import re
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from sports_analysis.football.clubs import club_key, russian_name

ENV_KEY = "BRAVE_SEARCH_API_KEY"
HOSTS = {"ligastavok.ru", "www.ligastavok.ru"}
PRICE = r"(\d{1,3}[.,]\d{2,3})"
RESULT = re.compile(rf"Победитель\s+Основное время\s+1\s+{PRICE}\s+[XХ]\s+{PRICE}\s+2\s+{PRICE}", re.I)
TOTAL = re.compile(rf"Мен\s+{PRICE}\s+5[.,]5\s+Бол\s+{PRICE}", re.I)


def clean(value):
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", value)).split())


def matching_page(game, hit):
    url = hit.get("url", "")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc not in HOSTS or not re.fullmatch(
            r"/sports/(?:football|ice-hockey)/[^/]+-id-\d+-service-id-\d+-ext-id-\d+/?", parsed.path):
        return None
    title = clean(hit.get("title", ""))
    fixture = re.search(r"матч\s+(.+?)\s+[-–—]\s+(.+?)\s*\((\d\d-\d\d-\d{4})\)", title, re.I)
    if not fixture or fixture[3] != game.start.strftime("%d-%m-%Y"):
        return None
    if tuple(map(club_key, fixture.group(1, 2))) != tuple(map(club_key, (game.home, game.away))):
        return None
    return url


def snapshot_html(game, results):
    pages = {}
    for hit in results:
        if url := matching_page(game, hit):
            pages.setdefault(url, []).extend([hit.get("description", ""), *hit.get("extra_snippets", [])])
    if len(pages) != 1:
        return "Не нашёл однозначную карточку матча «Лиги Ставок» на эту дату."
    (url, snippets), = pages.items()
    parsed = {"Исход за основное время": set(), "Тотал 5,5 за основное время": set()}
    for snippet in map(clean, snippets):
        if result := RESULT.search(snippet):
            parsed["Исход за основное время"].add(" / ".join(
                f"{side} {price.replace('.', ',')}" for side, price in zip(("П1", "Х", "П2"), result.groups())))
        total_block = re.search(r"\bТотал\s+Основное время\s+((?:Мен\s+[\d.,]+\s+[\d.,]+\s+Бол\s+[\d.,]+\s*)+)",
                                snippet, re.I)
        if total_block and (total := TOTAL.search(total_block[1])):
            parsed["Тотал 5,5 за основное время"].add(
                f"ТМ {total[1].replace('.', ',')} / ТБ {total[2].replace('.', ',')}")
    lines = ["<b>Лига Ставок · снимок линии из поиска</b>"]
    lines.extend(f"{market} — {next(iter(values))}" for market, values in parsed.items() if len(values) == 1)
    if len(lines) == 1:
        lines.append("Карточка найдена. Однозначно прочитать котировки из поиска не удалось.")
    lines.extend(("Время обновления цен неизвестно.", f'<a href="{escape(url)}">Открыть карточку матча</a>'))
    return "\n".join(lines)


def search(game):
    key = os.environ.get(ENV_KEY)
    if not key:
        return "Поиск «Лиги Ставок» пока ждёт подключение Brave Search API."
    sport = "ice-hockey" if game.league in {"nhl", "khl"} else "football"
    query = (f"site:ligastavok.ru/sports/{sport} {russian_name(game.home)} - "
             f"{russian_name(game.away)} {game.start:%d-%m-%Y} Основное время")
    params = urlencode({"q": query, "count": 6, "search_lang": "ru", "extra_snippets": "true"})
    request = Request(f"https://api.search.brave.com/res/v1/web/search?{params}",
                      headers={"X-Subscription-Token": key, "Accept": "application/json"})
    try:
        with urlopen(request, timeout=8) as response:
            results = json.load(response).get("web", {}).get("results", [])
        return snapshot_html(game, results)
    except (OSError, ValueError, TypeError, AttributeError):
        return "Поиск «Лиги Ставок» временно недоступен."
