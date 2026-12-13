from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from sports_analysis.journals import live_trial
from sports_analysis.hockey import nhl
from sports_analysis.telegram import telegram_bot as telegram


class LiveTrialTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 4, 0, 40, tzinfo=timezone.utc)
        self.game = nhl.Game("123", self.now - timedelta(minutes=40), "Торонто", "Флорида",
                             "STATUS_IN_PROGRESS", 20262027, 1, 2)
        self.state = {"id": 123, "gameState": "LIVE", "periodDescriptor": {"number": 2},
                      "clock": {"secondsRemaining": 800}, "homeTeam": {"score": 0},
                      "awayTeam": {"score": 1}}
        self.line = {"match_id": "123", "minutes": 60, "market": "1X2", "book": "BetBoom",
                     "observed_at": self.now.isoformat(), "score": [0, 1], "period": 2,
                     "seconds_remaining": 805, "prices": {"H": 4.2, "D": 4.3, "A": 1.8}}

    def test_records_same_snapshot_once_and_preserves_unknown_update_time(self):
        result = live_trial.nhl_snapshot(self.game, self.state, self.line, (2.5, 3.2), self.now)
        self.assertIn("неизвестно", result["reason"])
        self.assertEqual(result["clock"], 805)
        self.assertIsNone(result["quotes"][0]["updated_at"])
        self.assertAlmostEqual(sum(q["probability"] for q in result["quotes"]), 1)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "trial.sqlite3"
            a = live_trial.record(self.game, path=path, **result)
            b = live_trial.record(self.game, path=path, **result)
            self.assertEqual(a, b)
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM live_snapshots").fetchone()[0], 1)

    def test_rejects_stale_prices_wrong_period_and_changed_score(self):
        for changed in ({"score": [0, 0]}, {"minutes": 65},
                        {"updated_at": (self.now - timedelta(seconds=61)).isoformat()}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                live_trial.nhl_snapshot(self.game, self.state, self.line | changed, (2.5, 3.2), self.now)

    def test_rounds_threshold_up_and_requires_a_fresh_verified_price(self):
        self.assertEqual(live_trial.minimum_odds(.65), 1.62)
        self.assertEqual(live_trial.minimum_odds(.90), 1.40)
        self.assertIsNone(live_trial.minimum_odds(.549))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "trial.sqlite3"
            unchecked = live_trial.nhl_snapshot(self.game, self.state, self.line, (2.5, 3.2), self.now)
            live_trial.record(self.game, **unchecked, path=path)
            self.assertIsNone(live_trial.checked_nhl_prices(self.game, 2, 805, [0, 1], self.now, path=path))
            line = self.line | {"updated_at": (self.now - timedelta(seconds=10)).isoformat()}
            checked = live_trial.nhl_snapshot(self.game, self.state, line, (2.5, 3.2), self.now)
            live_trial.record(self.game, **checked, path=path)
            self.assertEqual(live_trial.checked_nhl_prices(self.game, 2, 805, [0, 1], self.now,
                                                          path=path)[0], self.line["prices"])
            self.assertIsNone(live_trial.checked_nhl_prices(self.game, 2, 805, [1, 1], self.now, path=path))
            later = self.now + timedelta(seconds=51)
            self.assertIsNone(live_trial.checked_nhl_prices(self.game, 2, 805, [0, 1], later, path=path))

    def test_live_button_routes_to_nhl_threshold_card(self):
        bot = object.__new__(telegram.Bot)
        bot.api = Mock()
        bot.games = Mock(return_value=([self.game], []))
        bot.queue_assistant = lambda task, *args: task(*args)
        with (patch.object(live_trial, "nhl_rates", return_value=(2, 3)),
              patch.object(live_trial, "nhl_state", return_value=self.state),
              patch.object(live_trial, "checked_nhl_prices", return_value=None),
              patch.object(live_trial, "record") as journal):
            bot.handle({"callback_query": {"id": "test", "data": "2026-12-04/nhl/123",
                                           "message": {"chat": {"id": 1}}}})
        text = bot.api.call_args.kwargs["text"]
        self.assertIn("сигнал от", text)
        self.assertIn("Свежая лайв-линия не подтверждена", text)
        self.assertIn("live:2026-12-04/nhl/123", str(bot.api.call_args.kwargs["reply_markup"]))
        self.assertIsNone(journal.call_args.kwargs["decision"])
        self.assertIn("minimum_odds", journal.call_args.kwargs["outcomes"]["A"])
