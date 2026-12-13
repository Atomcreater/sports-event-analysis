"""Источники результатов и котировок по турнирам."""
import csv
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from io import StringIO
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Competition:
    division: str
    sport: str
    timezone: str
    uefa: bool = False

    def results_url(self, year):
        if self.division == "RUS":
            if year <= 2025:
                return "https://www.football-data.co.uk/new/RUS.csv"
            return "https://footbolno.ru/data/league/235-matches.csv"
        if self.division == "UECL":
            return f"https://fixturedownload.com/feed/json/conference-league-{year}"
        if self.uefa and year < 2026:
            slug = "champions-league" if self.division == "UCL" else "europa-league"
            return f"https://fixturedownload.com/feed/json/{slug}-{year}"
        if self.uefa:
            return f"https://www.xgtables.io/data/v1/{self.division.lower()}/{year}/fixtures.csv"
        pair = f"{year % 100:02d}{(year + 1) % 100:02d}"
        return f"https://www.football-data.co.uk/mmz4281/{pair}/{self.division}.csv"


COMPETITIONS = {
    "rpl": Competition("RUS", "soccer_russia_premier_league", "Europe/Moscow"),
    "epl": Competition("E0", "soccer_epl", "Europe/London"),
    "bundesliga": Competition("D1", "soccer_germany_bundesliga", "Europe/Berlin"),
    "laliga": Competition("SP1", "soccer_spain_la_liga", "Europe/Madrid"),
    "serie-a": Competition("I1", "soccer_italy_serie_a", "Europe/Rome"),
    "ligue-1": Competition("F1", "soccer_france_ligue_one", "Europe/Paris"),
    "ucl": Competition("UCL", "soccer_uefa_champs_league", "Europe/Zurich", True),
    "uel": Competition("UEL", "soccer_uefa_europa_league", "Europe/Zurich", True),
    "uecl": Competition("UECL", "soccer_uefa_europa_conference_league", "Europe/Zurich", True),
}


@dataclass(frozen=True)
class DomesticCup:
    name: str
    league: str
    scoreboard: str
    odds_sport: str


DOMESTIC_CUPS = {
    "fa-cup": DomesticCup("Кубок Англии", "epl", "eng.fa", "soccer_fa_cup"),
    "dfb-pokal": DomesticCup("Кубок Германии", "bundesliga", "ger.dfb_pokal", "soccer_germany_dfb_pokal"),
    "copa-del-rey": DomesticCup("Кубок Испании", "laliga", "esp.copa_del_rey", "soccer_spain_copa_del_rey"),
    "coppa-italia": DomesticCup("Кубок Италии", "serie-a", "ita.coppa_italia", "soccer_italy_coppa_italia"),
    "coupe-de-france": DomesticCup("Кубок Франции", "ligue-1", "fra.coupe_de_france", "soccer_france_coupe_de_france"),
}


UEFA_CLUB_LEAGUES = ("ucl", "uel", "uecl")

ESPN_LEAGUES = {
    "rpl": "rus.1", "epl": "eng.1", "bundesliga": "ger.1", "laliga": "esp.1", "serie-a": "ita.1",
    "ligue-1": "fra.1", "ucl": "uefa.champions", "uel": "uefa.europa", "uecl": "uefa.europa.conf",
    **{key: cup.scoreboard for key, cup in DOMESTIC_CUPS.items()},
}


def espn_scoreboard(league, day):
    return (f"https://site.api.espn.com/apis/site/v2/sports/soccer/"
            f"{ESPN_LEAGUES[league]}/scoreboard?dates={day:%Y%m%d}&lang=ru")


def name_key(name):
    ascii_name = unicodedata.normalize("NFKD", name.casefold()).encode("ascii", "ignore").decode()
    return re.sub("[^a-z0-9]", "", ascii_name)


ALIASES = {}
for club, variants in {
    "Bayern Munich": ("Bayern", "Bayern München", "FC Bayern München", "FC Bayern Munich"),
    "Borussia Dortmund": ("Dortmund", "B. Dortmund"),
    "Barcelona": ("FC Barcelona",),
    "Atletico Madrid": ("Atleti", "Atlético de Madrid", "Atlético Madrid"),
    "Manchester City": ("Man City",),
    "Manchester United": ("Man United", "Man Utd"),
    "Newcastle United": ("Newcastle",),
    "Tottenham Hotspur": ("Tottenham", "Spurs"),
    "Paris Saint-Germain": ("Paris", "PSG", "Paris SG", "Paris S-G", "Paris Saint Germain"),
    "Inter": ("Inter Milan", "Internazionale"),
    "AC Milan": ("Milan",),
    "Lille": ("LOSC Lille", "LOSC"),
    "Stuttgart": ("VfB Stuttgart",),
    "Bayer Leverkusen": ("Leverkusen", "Bayer 04 Leverkusen"),
    "Eintracht Frankfurt": ("Frankfurt",),
    "RB Leipzig": ("Leipzig",),
    "Bodo/Glimt": ("Bodø/Glimt", "Bodø / Glimt", "Bodo Glimt"),
    "Bournemouth": ("AFC Bournemouth",),
    "Celta Vigo": ("Celta", "Celta de Vigo", "RC Celta"),
    "Dinamo Zagreb": ("GNK Dinamo", "Dinamo"),
    "Union Saint-Gilloise": ("Union SG", "Union St. Gilloise"),
    "Olympiacos": ("Olympiacos F.C.",),
    "Lyon": ("Olympique Lyonnais",),
    "Marseille": ("Olympique Marseille", "Olympique de Marseille"),
    "Ferencvaros": ("Ferencvárosi", "Ferencváros TC"),
    "Viktoria Plzen": ("Viktoria Plzeň",),
    "Shakhtar Donetsk": ("Shakhtar",),
    "Slovan Bratislava": ("S. Bratislava",),
    "Red Bull Salzburg": ("Salzburg", "RB Salzburg"),
    "Copenhagen": ("FC Copenhagen", "FC København"),
    "Sporting CP": ("Sporting Lisbon",),
    "PSV": ("PSV Eindhoven",),
    "Athletic Bilbao": ("Athletic Club",),
    "Borussia Monchengladbach": ("M'gladbach", "Borussia Mönchengladbach", "Monchengladbach"),
    "Real Betis": ("Betis",),
    "AZ Alkmaar": ("AZ",),
    "Omonia Nicosia": ("Omonia",),
}.items():
    for variant in (club, *variants):
        ALIASES[name_key(variant)] = club


def team_name(name):
    return ALIASES.get(name_key(name), name)


def uefa_history_csv(data, division):
    rows = json.loads(data)
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(("Div", "Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG"))
    for row in rows:
        if row["HomeTeamScore"] is None or row["AwayTeamScore"] is None:
            continue
        # Эти результаты не различают 90 минут и дополнительное время.
        # Групповой этап и общая фаза завершаются в основное время.
        round_number = str(row["RoundNumber"])
        if not round_number.isdecimal() or not 1 <= int(round_number) <= 8:
            continue
        if (division == "UECL" or len(rows) < 180) and int(round_number) > 6:
            continue
        day = datetime.fromisoformat(row["DateUtc"].replace("Z", "+00:00"))
        day = day.astimezone(ZoneInfo("Europe/Zurich")).strftime("%d/%m/%Y")
        writer.writerow((division, day, team_name(row["HomeTeam"]), team_name(row["AwayTeam"]),
                         row["HomeTeamScore"], row["AwayTeamScore"]))
    return output.getvalue().encode()


def uefa_csv(data, division):
    rows = csv.DictReader(data.decode("utf-8-sig").splitlines())
    required = {"phase", "home", "away", "kickoff_utc", "home_goals_90", "away_goals_90"}
    if not required.issubset(rows.fieldnames or []):
        raise ValueError("Неизвестный формат результатов еврокубка.")
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(("Div", "Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG"))
    for row in rows:
        if row["phase"] not in {"league", "knockout"} or not (row["home_goals_90"] and row["away_goals_90"]):
            continue
        kickoff = datetime.fromisoformat(row["kickoff_utc"].replace("Z", "+00:00"))
        day = kickoff.astimezone(ZoneInfo("Europe/Zurich")).strftime("%d/%m/%Y")
        # Одинаковый набор признаков для исторического архива и текущего сезона.
        writer.writerow((division, day, team_name(row["home"]), team_name(row["away"]),
                         row["home_goals_90"], row["away_goals_90"]))
    return output.getvalue().encode()
