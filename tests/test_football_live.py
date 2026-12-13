from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sports_analysis.telegram import bot_assistant
from sports_analysis.odds import espn_odds
from sports_analysis.football import football_live
from sports_analysis.telegram import telegram_bot as telegram


class FootballLiveTests(unittest.TestCase):
    def test_match_button_and_refresh_deliver_a_live_report(self):
        start = datetime(2026, 12, 3, 19, 0, tzinfo=telegram.MSK)
        game = telegram.Match("epl", "1", start, "Arsenal", "Chelsea", "STATUS_SECOND_HALF")
        bot = object.__new__(telegram.Bot)
        bot.api = Mock()
        bot.games = Mock(return_value=([game], []))
        bot.queue_assistant = lambda task, *args: task(*args)
        bot.game_analysis = Mock(side_effect=AssertionError("Предматчевый маршрут"))
        match_data = "2026-12-03/epl/1"
        with patch.object(telegram, "build_live_report", return_value="<b>Лайв-разбор</b>") as report:
            for callback in (match_data, f"live:{match_data}"):
                bot.handle({"callback_query": {"id": "test", "data": callback, "message": {"chat": {"id": 1}}}})
                sent = bot.api.call_args
                self.assertEqual(sent.args, ("sendMessage",))
                self.assertEqual(sent.kwargs["text"], "<b>Лайв-разбор</b>")
                button = sent.kwargs["reply_markup"]["inline_keyboard"][0][0]
                self.assertEqual(button["callback_data"], f"live:{match_data}")
            self.assertEqual(report.call_count, 2)

    def test_existing_goals_count_in_totals_and_handicaps(self):
        quotes = [("total_over_2.5", 2, "", None), ("handicap_home_-1", 2, "", None)]
        p, settlement = football_live.live_probabilities((2, 0), (0, 0), quotes)
        self.assertAlmostEqual(p["H"], 1)
        self.assertEqual(p["btts_yes"], 0)
        self.assertEqual(p["total_over_2.5"], 0)
        self.assertEqual(settlement["handicap_home_-1"], (1, 0))

    def test_espn_live_ignores_close_prices(self):
        summary = {"odds": [{"provider": {"name": "DraftKings"}, "moneyline": {
            side: {"close": {"odds": "+180"}, "live": {"odds": "+140"}}
            for side in ("home", "draw", "away")
        }}]}
        self.assertEqual(dict(espn_odds.draftkings_quotes(summary, "live")), dict.fromkeys("HDA", 2.4))
        del summary["odds"][0]["moneyline"]["draw"]["live"]
        self.assertEqual(list(espn_odds.draftkings_quotes(summary, "live")), [])

    def test_filters_old_prices_and_selects_eligible_live_market(self):
        now = datetime.now(timezone.utc)
        event = {"commence_time": (now - timedelta(minutes=60)).isoformat(), "bookmakers": [
            {"title": "Старый", "markets": [{"key": "totals", "last_update": (now - timedelta(seconds=90)).isoformat(),
                                          "outcomes": [{"name": "Under", "point": 2.5, "price": 5}]}]},
            {"title": "Свежий", "markets": [{"key": "totals", "last_update": now.isoformat(),
                                           "outcomes": [{"name": "Under", "point": 2.5, "price": 2}]}]},
        ]}
        game = SimpleNamespace(home="Arsenal", away="Chelsea")
        state = football_live.State("STATUS_SECOND_HALF", "60'", 60, (1, 0), ({}, {}))
        quotes = list(football_live.fresh_quotes(event, game, now))
        best, available = football_live.best_live_pick(state, (.4, .4), quotes)
        self.assertTrue(available)
        self.assertEqual((best[0]["key"], best[1]), ("total_under_2.5", "Свежий"))

    def test_signal_uses_fresh_batch_quotes_and_applies_both_thresholds(self):
        now = datetime.now(timezone.utc)
        game = SimpleNamespace(home="Arsenal", away="Chelsea")
        event = {"commence_time": (now - timedelta(hours=1)).isoformat(), "bookmakers": [
            {"title": "Источник", "last_update": now.isoformat(), "markets": [
                {"key": "totals", "outcomes": [{"name": "Under", "point": 2.5, "price": 1.60}]}]}]}
        state = football_live.State("STATUS_SECOND_HALF", "60'", 60, (1, 0), ({}, {}))
        self.assertEqual(list(football_live.fresh_quotes(event, game, now)), [])
        quotes = list(football_live.fresh_quotes(event, game, now, batch=True))
        self.assertIsNotNone(football_live.best_live_pick(state, (.4, .4), quotes, signal=True)[0])
        self.assertIsNone(football_live.best_live_pick(state, (.6, .6), quotes, signal=True)[0])
        cheap = [(quotes[0][0], 1.59, *quotes[0][2:])]
        self.assertIsNone(football_live.best_live_pick(state, (.4, .4), cheap, signal=True)[0])
        later = now + timedelta(seconds=46)
        self.assertEqual(list(football_live.fresh_quotes(event, game, later, batch=True)), [])

    def test_live_subscriptions_and_deduplication_are_separate_from_prematch(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "settings.sqlite3"
            game = SimpleNamespace(league="ucl", id="123")
            self.assertFalse(bot_assistant.live_subscription(1, path=path))
            self.assertTrue(bot_assistant.live_subscription(1, True, path))
            self.assertEqual(bot_assistant.signal_recipients(path), [])
            self.assertEqual(bot_assistant.live_recipients(game, path), [1])
            self.assertTrue(bot_assistant.claim_live_signal(1, game, path))
            self.assertFalse(bot_assistant.claim_live_signal(1, game, path))
            self.assertEqual(bot_assistant.live_recipients(game, path), [])
            self.assertFalse(bot_assistant.live_subscription(1, False, path))
            self.assertFalse(bot_assistant.claim_live_signal(1, SimpleNamespace(league="ucl", id="124"), path))

    def test_recent_goal_and_red_card(self):
        now = datetime.now(timezone.utc)
        self.assertTrue(football_live.recent_goal(
            {"keyEvents": [{"wallclock": now.isoformat(), "scoringPlay": True}]}, now))
        self.assertFalse(football_live.State("STATUS_SECOND_HALF", "60'", 60, (1, 0),
                                             ({"redCards": 1}, {"redCards": 0})).can_price)

    def test_report_requires_a_timestamped_bookmaker_quote(self):
        now = datetime.now(timezone.utc)
        start = (now - timedelta(hours=1)).astimezone(telegram.MSK)
        game = telegram.Match("epl", "1", start, "Arsenal", "Chelsea", "STATUS_SECOND_HALF")
        state = football_live.State("STATUS_SECOND_HALF", "60'", 60, (1, 0),
                                    ({"redCards": 0}, {"redCards": 0}))
        summary = {"odds": [{"provider": {"name": "DraftKings"}, "total": {
            "under": {"live": {"line": "u2.5", "odds": "+100"}}}}]}
        event = {"commence_time": start.isoformat(), "bookmakers": [
            {"title": "Источник с отметкой времени", "markets": [
                {"key": "totals", "last_update": now.isoformat(),
                 "outcomes": [{"name": "Under", "point": 2.5, "price": 2}]}]}]}
        with (patch.object(espn_odds, "fresh_summary", return_value=summary),
              patch.object(football_live, "parse_state", return_value=state),
              patch.object(telegram, "live_baseline", return_value=(1, 1)),
              patch.object(telegram.live_trial, "record") as journal,
              patch.object(football_live, "live_event", return_value=(None, "Линия недоступна")) as source):
            without_price = telegram.build_live_report(game)
            self.assertIn("Линия недоступна", without_price)
            self.assertIn("Оценка на 90 минут", without_price)
            self.assertNotIn("Кэф 2.00", without_price)
            self.assertEqual(journal.call_args.kwargs["quotes"], [])
            source.return_value = (event, None)
            self.assertIn("Кэф 2.00", telegram.build_live_report(game))
            entry = journal.call_args.kwargs
            self.assertEqual(entry["score"], (1, 0))
            self.assertEqual(entry["minutes"], 90)
            self.assertEqual(entry["decision"]["updated_at"], now.isoformat())
            self.assertEqual(entry["quotes"][0]["market"], "total_under_2.5")
