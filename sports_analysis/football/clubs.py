"""Единые имена клубов для расписания, архива и линии букмекера."""
import re
from pathlib import Path

from sports_analysis.football.competitions import name_key, team_name


def _lookup_key(name):
    if re.search(r"[а-яё]", name, re.I):
        return re.sub(r"[\W_]+", "", name.casefold().replace("ё", "е"))
    return name_key(team_name(name))


NAMES = {}
for row in Path(__file__).with_name("club_names.tsv").read_text(encoding="utf-8").splitlines():
    club, russian, *aliases = row.split("\t")
    for alias in (club, russian, *(aliases[0].split("|") if aliases else ())):
        if key := _lookup_key(alias):
            NAMES[key] = russian


def russian_name(name):
    return NAMES.get(_lookup_key(name), name)


def club_key(name):
    key = _lookup_key(name)
    return NAMES.get(key, key)
