"""Контекст АПЛ из архива Fantasy Premier League и предматчевых снимков."""
import csv
import gzip
import json
import re
import ssl
import subprocess
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from statistics import fmean
from urllib.error import URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


NAMES = {"Man Utd": "Man United", "Spurs": "Tottenham",
         "Sheffield Utd": "Sheffield United", "Coventry City": "Coventry",
         "Hull City": "Hull", "Ipswich Town": "Ipswich"}
LONDON = ZoneInfo("Europe/London")
FEATURES = (
    "xG команды за последние игры", "xG соперников против этой защиты",
    "xG+xA стартового состава за последние игры", "xG+xA состава соперника",
    "доля недавних стартов у состава", "доля недавних стартов у состава соперника",
    "борьба за первое место или сохранение места в лиге", "турнирная мотивация соперника",
)


def build_archive(paths, matches, output, *, verbose=True):
    match_index = {(m.day.isoformat(), m.home, m.away): m for m in matches}
    archive = []
    for path in paths:
        fixtures = defaultdict(lambda: [[], []])
        with path.open(encoding="utf-8-sig", newline="") as source:
            for row in csv.DictReader(source):
                if row["kickoff_time"] and row["team_h_score"] and row["team_a_score"]:
                    fixtures[row["fixture"]][row["was_home"] != "True"].append(row)
        for home, away in fixtures.values():
            if not home or not away:
                continue
            kickoff = datetime.fromisoformat(home[0]["kickoff_time"].replace("Z", "+00:00"))
            day = kickoff.astimezone(LONDON).date().isoformat()
            names = [NAMES.get(side[0]["team"], side[0]["team"]) for side in (home, away)]
            match = match_index.get((day, *names))
            if not match or [match.hg, match.ag] != [int(home[0][key]) for key in ("team_h_score", "team_a_score")]:
                continue
            players = []
            for side in (home, away):
                players.append([
                    [int(r["element"]), int(r["starts"] or 0), float(r["expected_goals"] or 0),
                     float(r["expected_assists"] or 0)]
                    for r in side if r["position"] != "MNG" and (int(r["minutes"] or 0) or int(r["starts"] or 0))
                ])
            archive.append([day, *names, players])
    if not archive:
        raise ValueError("Архив FPL не совпал с матчами АПЛ.")
    keys = [tuple(row[:3]) for row in archive]
    if len(set(keys)) != len(keys):
        raise ValueError("В архиве FPL есть дубликаты матчей.")
    with gzip.open(output, "wt", encoding="utf-8") as stream:
        json.dump(sorted(archive), stream, separators=(",", ":"))
    if verbose:
        print(f"Сопоставлено матчей FPL: {len(archive)}")


def read_archive(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return {(date.fromisoformat(day), home, away): players
                for day, home, away, players in json.load(stream)}


def download(url):
    request = Request(url,
                      headers={"User-Agent": "EPL forecaster"})
    try:
        with urlopen(request, timeout=20) as response:
            return response.read()
    except URLError as error:
        if not isinstance(error.reason, ssl.SSLCertVerificationError):
            raise
        # Системный curl может использовать хранилище сертификатов ОС.
        fetched = subprocess.run(
            ["curl", "-fsSL", "--max-time", "20", request.full_url],
            capture_output=True, check=False,
        )
        if fetched.returncode:
            raise ValueError("Не удалось загрузить данные через системный curl.") from error
        return fetched.stdout


def player_availability(player):
    status = player["status"]
    if status == "s":
        return "дисквалификация"
    if status == "i":
        return "недоступен по данным FPL"
    if status != "d":
        return None
    news = player.get("news", "")
    if player.get("chance") == 0 or re.search(
            r"\b(?:ruled out|will miss|will not play|won't play)\b", news, re.I):
        return "пропустит матч"
    return "под вопросом"


def current_status():
    payload = json.loads(download("https://fantasy.premierleague.com/api/bootstrap-static/"))
    teams = {team["id"]: NAMES.get(team["name"], team["name"]) for team in payload["teams"]}
    players = [{"id": p["id"], "team": teams[p["team"]],
                "name": p["web_name"], "status": p["status"], "news": p["news"],
                "chance": p.get("chance_of_playing_next_round"), "news_added": p.get("news_added")}
               for p in payload["elements"] if p["status"] in {"i", "s", "d"}]
    return {"observed_at": datetime.now(timezone.utc).isoformat(), "players": players}


def capture(path):
    snapshot = current_status()
    with path.open("x", encoding="utf-8") as stream:
        json.dump(snapshot, stream, ensure_ascii=False, indent=2)
    print(f"Снимок FPL сохранён, записей: {len(snapshot['players'])}")


def pre_match(path, kickoff):
    with path.open(encoding="utf-8") as stream:
        snapshot = json.load(stream)
    return validate_snapshot(snapshot, kickoff)


def validate_snapshot(snapshot, kickoff):
    observed = datetime.fromisoformat(snapshot["observed_at"].replace("Z", "+00:00"))
    if observed.tzinfo is None or kickoff.tzinfo is None or observed >= kickoff:
        raise ValueError("Снимок должен иметь часовой пояс и быть получен до начала матча.")
    if kickoff.timestamp() - observed.timestamp() > 48 * 3600:
        raise ValueError("Снимок должен быть получен в последние 48 часов до начала матча.")
    return snapshot


class Context:
    def __init__(self, archive):
        self.archive = archive
        self.recent = defaultdict(list)
        self.last_seen = {}
        self.points = defaultdict(Counter)
        self.games = defaultdict(Counter)

    def motivation(self, season, team):
        games = self.games[season][team]
        table = self.points[season]
        if games < 28 or len(self.games[season]) != 20:
            return 0.
        # Границы по очкам на данный момент, без итоговой таблицы сезона.
        points = sorted((table[t] for t in self.games[season]), reverse=True)
        own = table[team]
        return float(points[0] - own <= 6 or abs(points[16] - own) <= 6)

    def side(self, season, team, starters, excluded):
        recent = self.recent[season, team][-5:]
        prior = len(recent)
        starts = Counter()
        form = Counter()
        for own, _ in recent:
            for player, started, xg, xa in own:
                starts[player] += started
                form[player] += xg + xa
        if starters is None:
            starters = [player for player, _ in starts.most_common() if player not in excluded][:11]
        own_xg = (sum(sum(p[2] for p in own) for own, _ in recent) + 4.2) / (prior + 3)
        allowed_xg = (sum(sum(p[2] for p in away) for _, away in recent) + 4.2) / (prior + 3)
        return (own_xg, allowed_xg, sum(form[p] for p in starters) / max(1, prior),
                sum(starts[p] for p in starters) / (11 * max(1, prior)))

    def features(self, season, home, away, squads, unavailable):
        h, a = [self.side(season, team, squads.get(team), unavailable.get(team, set()))
                for team in (home, away)]
        hm, am = (self.motivation(season, team) for team in (home, away))
        return ((h[0], a[1], h[2], a[2], h[3], a[3], hm, am),
                (a[0], h[1], a[2], h[2], a[3], h[3], am, hm))

    def update(self, match):
        self.games[match.season].update((match.home, match.away))
        table = self.points[match.season]
        table[match.home] += 3 if match.hg > match.ag else int(match.hg == match.ag)
        table[match.away] += 3 if match.ag > match.hg else int(match.hg == match.ag)
        data = self.archive.get((match.day, match.home, match.away))
        if data:
            home, away = data
            for team in (match.home, match.away):
                self.last_seen[match.season, team] = match.day
            self.recent[match.season, match.home].append((home, away))
            self.recent[match.season, match.away].append((away, home))


def rows_with_context(rows, context, projected=False):
    output = []
    start = 0
    while start < len(rows):
        day = rows[start][0].day
        end = start
        while end < len(rows) and rows[end][0].day == day:
            match, home, away = rows[end]
            data = context.archive.get((day, match.home, match.away))
            if data:
                squads = {team: [p[0] for p in side if p[1]] for team, side
                          in zip((match.home, match.away), data)}
                if all(len(squad) == 11 for squad in squads.values()):
                    h, a = context.features(match.season, match.home, match.away, {} if projected else squads, {})
                    output.append((match, home + h, away + a))
            end += 1
        for match, _, _ in rows[start:end]:
            context.update(match)
        start = end
    return output
