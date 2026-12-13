from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from sports_analysis.journals import prematch_trial as trial
from sports_analysis.telegram.telegram_bot import Match


class PrematchTrialTests(TestCase):
    def setUp(self):
        self.start = datetime(2026, 12, 3, 21, tzinfo=trial.MSK)
        self.now = self.start - timedelta(minutes=28)
        self.game = Match("epl", "1", self.start, "Arsenal", "Chelsea", "STATUS_SCHEDULED")
        self.line = {
            "book": trial.BOOK, "market": "1X2", "minutes": 90, "home": self.game.home,
            "away": self.game.away, "kickoff": self.start.isoformat(),
            "updated_at": (self.now - timedelta(seconds=10)).isoformat(),
            "prices": {"H": 1.8, "D": 3.2, "A": 5.2},
        }

    def test_requires_matching_fresh_update_and_fixed_window(self):
        for update in ("2026-12-03T20:32:00", (self.now - timedelta(minutes=6)).isoformat()):
            with self.assertRaises(ValueError):
                trial.snapshot(self.game, self.now, self.line | {"updated_at": update}, None)
        with self.assertRaises(ValueError):
            trial.snapshot(self.game, self.now, self.line | {"book": "Другой букмекер"}, None)
        with self.assertRaises(ValueError):
            trial.snapshot(self.game, self.start, self.line, None)

    def test_snapshot_is_immutable_and_report_compares_choices(self):
        forecast = {"rates": (2.5, .4)}
        row = trial.snapshot(self.game, self.now, self.line, forecast)
        self.assertEqual({pick["key"] for pick in row["decisions"].values()}, {"H"})
        with TemporaryDirectory() as directory:
            path = Path(directory) / "trial.sqlite3"
            self.assertTrue(trial.save(path, row))
            self.assertFalse(trial.save(path, trial.snapshot(self.game, self.now, None, None)))
            result = SimpleNamespace(day=self.start.astimezone(trial.LONDON).date(),
                                     home=self.game.home, away=self.game.away, hg=2, ag=0)
            with patch.object(trial.epl, "load", return_value=[result]):
                report = trial.report(path)
            self.assertEqual(report.count("выбор 1/1 · рассчитано 1 · ROI +80.00%"), 4)
