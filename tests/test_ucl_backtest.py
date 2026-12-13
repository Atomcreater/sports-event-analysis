from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from sports_analysis.football.clubs import club_key
from sports_analysis.football.epl import Match
from sports_analysis.football.ucl_archive import corner_history, parse_summary
from sports_analysis.backtests.ucl_backtest import build_rows


class UclBacktestTests(TestCase):
    def test_corner_archive_excludes_same_day_and_future_results(self):
        days = ["2026-12-07", "2026-12-08", "2026-12-09"]
        rows = {str(i): {"day": day, "teams": [{"team": "home", "corners": 3},
                                                {"team": "away", "corners": 6}]}
                for i, day in enumerate(days)}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "match-stats.json"
            path.write_text(json.dumps(rows), encoding="utf-8")
            matches = corner_history(path, date(2026, 12, 8))
        self.assertEqual([(m.day.isoformat(), m.corner_counts) for m in matches], [(days[0], (3, 6))])

    def test_completed_protocol_keeps_zero_shots_and_rejects_extra_time(self):
        sides = [{"homeAway": side, "score": "0", "team": {"id": team_id, "displayName": team}}
                 for side, team_id, team in (("home", "1", "Arsenal"), ("away", "2", "Inter"))]
        match = {"id": "10", "date": "2026-09-10T18:00Z", "competitors": sides,
                 "status": {"type": {"name": "STATUS_FULL_TIME"}}}
        summary = {"header": {"competitions": [match]}, "boxscore": {"teams": [
            {"team": {"id": "1"}, "statistics": [{"name": "shotsOnTarget", "displayValue": "0"}]},
        ]}}
        record = parse_summary(summary, "10")
        self.assertEqual([side["shots"] for side in record["teams"]], [0, None])
        match["status"]["type"]["name"] = "STATUS_FINAL_AET"
        self.assertIsNone(parse_summary(summary, "10"))

    def test_current_match_shots_are_never_used_for_its_prediction(self):
        arsenal, inter = map(club_key, ("Arsenal", "Inter"))
        days = [date(2026, 9, day) for day in (8, 15, 22)]
        matches = [Match(day, 2026, "Arsenal", "Inter", 1, 0, None, None, None, None) for day in days]
        archive = {(day.isoformat(), arsenal, inter): {"teams": [
            {"team": arsenal, "goals": 1, "shots": 7, "starters": ["A"]},
            {"team": inter, "goals": 0, "shots": 2, "starters": ["I"]},
        ]} for day in days}
        rows = list(build_rows(matches, archive))
        archive[days[-1].isoformat(), arsenal, inter]["teams"][0]["shots"] = 20
        self.assertEqual(rows, list(build_rows(matches, archive)))
        self.assertEqual(rows[0][1][-4:], (0., 0., 0., 0.))
        self.assertTrue(rows[-1][-2])
