from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from sports_analysis.telegram import telegram_bot
from sports_analysis.football import ucl_lineups
from sports_analysis.football import ucl_squad_model


class UclLineupTests(TestCase):
    def test_squad_adjustment_moves_totals_and_ignores_future_matches(self):
        day = date(2026, 12, 8)
        first = set(map(str, range(11)))
        second = set(map(str, range(11, 22)))
        rows = [(day - timedelta(days=i), frozenset(xi), goals, 0)
                for i, xi, goals in ((4, first, 3), (6, second, -1), (12, second, -1), (0, first, 30))]
        self.assertGreater(ucl_squad_model.impact(rows, first, day)[0], 0)
        self.assertLess(ucl_squad_model.impact(rows, second, day)[0], 0)
        self.assertEqual(ucl_squad_model.impact(rows, first, day),
                         ucl_squad_model.impact(rows[:-1], first, day))
        self.assertIsNone(ucl_squad_model.impact(rows, {"1", "2"}, day))

    def test_preview_keeps_match_day_and_separates_absences_from_doubts(self):
        xi = ", ".join(f"Player {i}" for i in range(11))
        html = (f"<h3>Tuesday 8 December</h3><h4><a>Viking vs Feyenoord</a> (18:45)</h4>"
                f"<p><b>Viking</b>: {xi}<br/><b>Out</b>: Smith (suspended)"
                f"<br/><b>Doubtful</b>: Jones (knee)<br/><b>Misses next match if booked</b>: Lee</p>")
        rows = ucl_lineups.preview_matches(html)[("Tuesday 8 December", "Викинг", "Фейеноорд")]
        self.assertEqual(len(rows["Викинг"]["players"]), 11)
        self.assertEqual(rows["Викинг"]["out"], "Smith (suspended)")
        self.assertEqual(rows["Викинг"]["doubtful"], "Jones (knee)")

    def test_official_lineup_replaces_preview_and_rotation_uses_player_ids(self):
        def squad(ids):
            return {str(i): f"Player {i}" for i in ids}

        def roster(team, ids):
            return {"team": {"id": team}, "roster": [
                {"starter": True, "athlete": {"id": i, "displayName": name}}
                for i, name in squad(ids).items()
            ]}

        game = SimpleNamespace(id="1", home="Viking", away="Feyenoord",
                               start=datetime.fromisoformat("2026-12-08T20:45:00+03:00"))
        match = {"id": "1", "competitors": [
            {"homeAway": "home", "team": {"id": "100"}}, {"homeAway": "away", "team": {"id": "200"}},
        ]}
        summary = {"header": {"competitions": [match]}, "rosters": [roster("100", range(1, 12))]}
        key = ("Tuesday 8 December", "Викинг", "Фейеноорд")
        previews = {key: {"Викинг": {"players": list(squad(range(20, 31)).values()), "out": "Smith"}}}
        with patch.object(ucl_lineups, "match_summary", return_value=summary), \
             patch.object(ucl_lineups, "previous_starters", return_value=squad(range(11))), \
             patch.object(ucl_lineups, "uefa_preview", return_value=("https://www.uefa.com/", previews)):
            context = ucl_lineups.match_context(game)
        home, away = context["teams"]
        self.assertTrue(home["confirmed"])
        self.assertEqual(home["changes"], 1)
        self.assertEqual(home["players"][0], "Player 1")
        self.assertEqual(home["out"], "Smith")
        self.assertFalse(away["confirmed"])
        self.assertIn("Изменения в старте с прошлого матча ЛЧ · 1 из 11.",
                      telegram_bot.format_ucl_squads(context))
