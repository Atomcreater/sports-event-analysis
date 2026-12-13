from datetime import date, datetime
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sports_analysis.football.clubs import club_key
from sports_analysis.football.uefa_domestic_form import blend_rates, domestic_results, external_form, recent_form


class UefaDomesticFormTests(unittest.TestCase):
    def test_all_competitions_includes_cup_and_excludes_friendlies(self):
        day = date(2026, 12, 8)
        kickoff = datetime.fromisoformat("2026-12-08T20:00Z")
        games = []
        for event_id, league in (("9", "ger.dfb_pokal"), ("10", "club.friendly")):
            games.append({
                "id": event_id, "date": "2026-12-01T19:00Z", "season": {"displayName": league},
                "competitions": [{
                    "status": {"type": {"name": "STATUS_FULL_TIME"}},
                    "competitors": [
                        {"id": "1", "score": {"value": 6, "$ref": f"/leagues/{league}/events/{event_id}/scores"}},
                        {"id": "2", "team": {"displayName": "Hertha"}, "score": {"value": 1}},
                    ],
                }],
            })
        result = domestic_results({"team": {"id": "1"}, "events": games}, "1", kickoff, day,
                                  all_competitions=True)
        self.assertEqual(list(result), ["ger.dfb_pokal"])
        self.assertEqual(result["ger.dfb_pokal"]["9"], (date(2026, 12, 1), 5, "ger.dfb_pokal", "Hertha", 6, 1))

    def test_external_form_uses_verified_domestic_results_before_match(self):
        args = SimpleNamespace(event_id="5", date=date(2026, 12, 8),
                               kickoff=datetime.fromisoformat("2026-12-08T17:45:00+00:00"))
        match = {"id": "5", "competitors": [{"team": {"id": "510", "displayName": "Viking FK"}}]}
        def result(event_id, league, played, status="STATUS_FULL_TIME"):
            score = {"value": 4.0, "$ref": f"https://example.test/leagues/{league}/events/{event_id}/scores/38"}
            return {"id": event_id, "date": played, "season": {"displayName": "Norwegian Eliteserien"},
                    "competitions": [{"status": {"type": {"name": status}}, "competitors": [
                        {"id": "510", "score": score}, {"id": "20", "score": {"value": 1.0}},
                    ]}]}

        schedule = {"team": {"id": "510"}, "events": [
            result("1", "nor.1", "2026-12-05T16:00Z"),
            result("2", "nor.cup", "2026-12-02T16:00Z"),
            result("3", "nor.1", "2026-12-09T16:00Z"),
            result("4", "nor.1", "2026-12-07T16:00Z", "STATUS_SCHEDULED"),
        ]}
        with patch("sports_analysis.odds.espn_odds.match_summary", return_value={"header": {"competitions": [match]}}), \
             patch("sports_analysis.odds.espn_odds.team_schedule", return_value=schedule), \
             patch("sports_analysis.telegram.bot_assistant.choose_domestic_league", return_value="nor.1") as qwen:
            data = external_form(args, ["Viking"])
        self.assertEqual(data, {"Viking": ([(date(2026, 12, 5), 3)], "Norwegian Eliteserien")})
        self.assertEqual(list(qwen.call_args.args[1]), ["nor.1"])

    def test_form_only_uses_recent_matches_before_prediction_date(self):
        day = date(2026, 12, 8)
        history = {club_key("Manchester United"): [
            (date(2026, 9, 1), 9), (date(2026, 12, 5), 2), (day, 10),
        ]}
        self.assertEqual(recent_form(history, "Manchester United", day), (.5, 1))
        self.assertEqual(recent_form(history, "Sabah", day), (0, 0))

    def test_relative_strength_adjustment_preserves_match_total(self):
        home, away = blend_rates(2.13, 1.33, 1.07, 2.45)
        self.assertAlmostEqual(home + away, 3.46)
        self.assertLess(home, 2.13)
        self.assertGreater(away, 1.33)
