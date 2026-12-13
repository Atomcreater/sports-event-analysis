from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from unittest import TestCase
from unittest.mock import Mock, patch

from sports_analysis.journals import bet_trial as journal
from sports_analysis.telegram.telegram_bot import Bot, Match


class JournalTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "journal.sqlite3"
        self.now = datetime(2026, 12, 3, 12, tzinfo=journal.MSK)
        self.start = self.now + timedelta(hours=1)

    def leg(self, ident, market, *, reference=False):
        return {"league": "epl", "match_id": str(ident), "kickoff": self.start.isoformat(),
                "title": f"Матч {ident}", "market": market, "odds": "2",
                "odds_reference": reference}

    def view(self, results):
        updates = {("epl", str(ident)): ("Ждёт расчёта", result) for ident, result in results.items()}
        with patch.object(journal, "match_updates", return_value=updates):
            return journal.statistics_view(1, 1, self.start + timedelta(hours=2), self.path)

    def test_confirmed_forecast_and_reconstructed_profit_are_independent(self):
        game = Match("epl", "1", self.start, "Arsenal", "Chelsea", "STATUS_SCHEDULED")
        forecast = journal.remember(1, 1, game, journal.Pick("H", "П1", "2.5", .68), self.now, self.path)
        placed = journal.remember(1, 1, game, journal.Pick("A", "П2", "2", journal.RECEIPT_ONLY),
                                  self.now, self.path, from_receipt=True)
        journal.confirm(1, 1, placed, self.now, "2", self.path, amount="100", from_receipt=True)
        legs = [self.leg(2, "H", reference=True), self.leg(3, "H")]
        express = journal.remember_express(1, 1, legs, Decimal(4), Decimal(100), self.now, self.path)
        journal.confirm_express(1, 1, express, self.now, self.path, from_receipt=True)

        view = self.view({ident: journal.Result(1, 0) for ident in (1, 2, 3)})
        self.assertEqual(view.profit_cents, -10_000)
        self.assertIn("ROI -100,00%", view.report)
        self.assertIn("ROI +150,00%", view.report)
        self.assertIn("ROI +300,00%", view.report)
        self.assertEqual(view.rate, "0,0% (0 из 1)")
        row = next(row for row in view.rows if row.get("forecast_only"))
        self.assertEqual((row["id"], row["profit_cents"]), (forecast, 15_000))
        with journal.journal(self.path) as db:
            db.executemany("INSERT INTO winrate_inclusions VALUES (?, ?)",
                           [("forecast", forecast), ("express", express)])
        updated = self.view({})
        self.assertEqual(updated.rate, "75,0% (3 из 4)")
        self.assertEqual(updated.profit_cents, view.profit_cents)
        _, history = updated.groups()
        displayed = [row for row in updated.recent_history(history) if row["match_id"] == "1"]
        self.assertEqual([row["id"] for row in displayed], [placed])
        self.assertNotIn("условный прогноз", "\n".join(updated.history_pages()))

    def test_coupon_legs_remain_separate_and_legacy_results_are_reused(self):
        first = [self.leg(1, "H"), self.leg(2, "A")]
        second = [self.leg(1, "A"), self.leg(3, "D")]
        first_id = journal.remember_express(1, 1, first, Decimal(4), Decimal(100), self.now, self.path)
        second_id = journal.remember_express(1, 1, second, Decimal(4), Decimal(100), self.now, self.path)
        with journal.journal(self.path) as db:
            db.execute("UPDATE expresses SET placed=? WHERE id=?", (self.now.isoformat(), first_id))
            journal.add_express_leg(db, 1, 1, first[0] | {"outcome": "win"}, self.now.isoformat())
        journal.confirm_express(1, 1, second_id, self.now, self.path)
        for _ in range(2):
            rows = [row for row in self.view({}).rows if row["match_id"] == "1"]
            self.assertEqual([(row["express_id"], row["market"], row["outcome"]) for row in rows],
                             [(first_id, "H", "win"), (second_id, "A", None)])

    def test_forecast_uses_original_price_and_flat_stake_after_confirmation(self):
        game = Match("epl", "1", self.start, "Arsenal", "Chelsea", "STATUS_SCHEDULED")
        first = journal.remember(1, 1, game, journal.Pick("H", "П1", "2.5", .65), self.now, self.path)
        journal.confirm(1, 1, first, self.now, "2", self.path, amount="300")
        view = self.view({1: journal.Result(1, 0)})
        self.assertEqual(view.profit_cents, 30_000)
        self.assertEqual([row["profit_cents"] for row in view.rows if row.get("forecast_only")], [15_000])

    def test_postponed_coupon_is_flagged_and_excluded_from_turnover(self):
        game = Match("epl", "1", self.start, "Arsenal", "Chelsea", "STATUS_SCHEDULED")
        ident = journal.remember(1, 1, game, journal.Pick("H", "П1", "2", .65), self.now, self.path)
        journal.confirm(1, 1, ident, self.now, "2", self.path, amount="100")
        with patch.object(journal, "match_updates", return_value={("epl", "1"): ("Перенесён", None)}):
            view = journal.statistics_view(1, 1, self.start, self.path)
        self.assertIn("Требуется сверка с букмекером · исходов 1", view.report)
        self.assertIn("Подтверждённые купоны · рассчитано 0 из 1", view.report)
        self.assertEqual(view.rows[0]["progress"], "Сверить купон · матч перенесён")

    def test_express_recalculates_a_half_win_and_a_push(self):
        legs = [self.leg(1, "total_over_2.75"), self.leg(2, "total_over_2")]
        ident = journal.remember_express(1, 1, legs, Decimal(4), Decimal(100), self.now, self.path)
        journal.confirm_express(1, 1, ident, self.now, self.path)
        view = self.view({1: journal.Result(2, 1), 2: journal.Result(1, 1)})
        self.assertEqual(view.profit_cents, 5_000)

    def test_express_counts_each_result_but_loses_one_stake(self):
        legs = [self.leg(1, "H"), self.leg(2, "A")]
        ident = journal.remember_express(1, 1, legs, Decimal(4), Decimal(100), self.now, self.path)
        journal.confirm_express(1, 1, ident, self.now, self.path)
        view = self.view({1: journal.Result(1, 0), 2: journal.Result(2, 0)})
        self.assertEqual(view.rate, "50,0% (1 из 2)")
        self.assertEqual(view.profit_cents, -10_000)
        self.assertIn("оборот 100 ₽", view.report)

    def test_default_view_shows_five_distinct_matches_and_history_pages(self):
        for i in range(1, 8):
            game = Match("epl", str(i), self.start + timedelta(minutes=i), f"Хозяева {i}", "Гости",
                         "STATUS_SCHEDULED")
            ident = journal.remember(1, 1, game, journal.Pick("H", "П1", "2", .65), self.now, self.path)
            journal.confirm(1, 1, ident, self.now, "2", self.path, amount="100")
        view = self.view({i: journal.Result(1, 0) for i in range(1, 7)})
        active, history = view.groups()
        self.assertEqual([row["match_id"] for row in active], ["7"])
        self.assertEqual({row["match_id"] for row in view.recent_history(history)}, {"2", "3", "4", "5", "6"})
        self.assertIn("История · последние", str(view.rich_messages()))
        self.assertEqual(len(view.history_pages()), 2)
        self.assertIn(view.profit_summary, view.plain_messages()[-1])

        bot = object.__new__(Bot)
        bot.api = Mock()
        bot.recent_lock = Lock()
        bot.statistics_archives = {}
        bot.send_statistics(1, 1, self.now, view=view)
        summary = bot.api.call_args.kwargs
        self.assertIn("Винрейт теста", summary["text"])
        self.assertNotIn("Подтверждённые купоны · рассчитано", summary["text"])
        button, details_button = summary["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(button["text"], "История")
        self.assertEqual(details_button["text"], "Итоги и разборы")

        def tap(data):
            bot.api.reset_mock()
            bot.handle({"callback_query": {"id": "test", "from": {"id": 1}, "data": data,
                                           "message": {"chat": {"id": 1, "type": "private"}}}})
            self.assertEqual([call.args[0] for call in bot.api.call_args_list],
                             ["answerCallbackQuery", "sendMessage"])
            return bot.api.call_args.kwargs

        first = tap(button["callback_data"])
        self.assertIn("1/2", first["text"])
        next_button = first["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(next_button["text"], "Ещё")
        second = tap(next_button["callback_data"])
        self.assertIn("2/2", second["text"])
        self.assertIn("Хозяева 1", second["text"])
        self.assertNotIn("reply_markup", second)

        details = tap(details_button["callback_data"])
        self.assertIn("Итоги и разборы", details["text"])
        self.assertIn("Подтверждённые купоны · рассчитано", details["text"])

    def test_details_paginate_without_exceeding_message_limit(self):
        notes = [f"Разбор №{i} " + "<" * 800 for i in range(5)]
        view = journal.StatisticsView([], "Итоги", notes, "75%")
        pages = view.details_pages()
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(0 < len(page) <= 3400 for page in pages))
        self.assertEqual(sum(page.count("&lt;") for page in pages), 4000)
