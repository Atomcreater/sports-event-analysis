from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sports_analysis.telegram.analysis_cache import AnalysisCache
from sports_analysis.telegram import telegram_bot as telegram


class OutcomeSnapshotsTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "cache.sqlite3"
        self.cache = AnalysisCache(self.path)
        start = datetime.now(timezone.utc) + timedelta(hours=1)
        self.game = telegram.Match("epl", "1", start, "Arsenal", "Chelsea", "STATUS_SCHEDULED")
        self.forecast = {"rates": (1.7, 0.9), "extra": {}, "home": "Arsenal", "away": "Chelsea"}

    def snapshots(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT captured_at, payload FROM epl_outcome_snapshots").fetchall()

    def test_saves_one_complete_espn_line_without_changing_candidate_output(self):
        quotes = [("H", 1.8), ("D", 4.1), ("A", 4.5)]
        with patch.object(telegram.espn_odds, "football_prices", return_value=quotes) as fetch:
            actual = telegram.football_prices(self.game, self.forecast, True,
                                             save_outcomes=self.cache.save_epl_outcomes)
            fetch.assert_called_once_with(self.game)
            reference = telegram.football_prices(self.game, self.forecast, True)
        self.assertEqual(actual, reference)
        [(captured_at, payload)] = self.snapshots()
        self.assertLess(captured_at, self.game.start.timestamp())
        payload = json.loads(payload)
        self.assertEqual(payload["quotes"], [1.8, 4.1, 4.5])
        self.assertAlmostEqual(sum(payload["current"].values()), 1)

    def test_skips_incomplete_line_and_keeps_earliest_prematch_snapshot(self):
        with patch.object(telegram.espn_odds, "football_prices", return_value=[("H", 1.8), ("A", 4.5)]):
            priced = telegram.football_prices(self.game, self.forecast, True,
                                              save_outcomes=self.cache.save_epl_outcomes)
        self.assertIsNone(priced["mixed_outcomes"])
        start = self.game.start.timestamp()
        self.cache.save_epl_outcomes(self.game, start, {"rejected": True})
        self.assertEqual(self.snapshots(), [])
        self.cache.save_epl_outcomes(self.game, start - 60, {"first": False})
        self.cache.save_epl_outcomes(self.game, start - 120, {"first": True})
        self.cache.save_epl_outcomes(self.game, start - 90, {"first": False})
        self.assertEqual(self.snapshots(), [(start - 120, json.dumps({"first": True}))])

    def test_blend_drives_1x2_candidates_and_card(self):
        forecast = self.forecast | {"rates": (2.8, .5), "details": ["1X2", "Базовый прогноз"]}
        quotes = [("H", 1.65), ("D", 5), ("A", 7), ("total_over_2.5", 2)]
        with patch.object(telegram.espn_odds, "football_prices", return_value=quotes):
            priced = telegram.football_prices(self.game, forecast, True)
        base = telegram.probabilities(*forecast["rates"])
        expected = (base["H"] + telegram.no_vig([1.65, 5, 7])[0]) / 2
        picks = {row["key"]: row for row in priced["candidates"]}
        self.assertAlmostEqual(picks["H"]["probability"], expected)
        self.assertAlmostEqual(picks["total_over_2.5"]["probability"], base["total_over_2.5"])
        report = telegram.format_report(
            self.game, forecast, telegram.bet_trial.Pick(**picks["H"]), priced["notices"],
            priced["available"], mixed_outcomes=priced["mixed_outcomes"])
        self.assertIn(f"{expected:.1%}", report)
        self.assertNotIn("Базовый прогноз", report)
