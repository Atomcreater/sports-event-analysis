"""Проверки диалога на фиксированных расписании, времени и журнале."""
from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch

from sports_analysis.journals import bet_trial
from sports_analysis.telegram import telegram_bot as telegram


class AssistantTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 2, 21, 58, tzinfo=telegram.MSK)
        self.today = self.now.date()
        self.tomorrow = self.today + timedelta(days=1)
        with patch.object(telegram, "AnalysisCache"):
            self.bot = telegram.Bot("test")
        self.addCleanup(self.bot.assistant_jobs.shutdown)
        self.addCleanup(self.bot.signal_jobs.shutdown)
        self.bot.api = Mock()
        self.football = self.match("epl", "1", 32, "Халл Сити")
        self.finished = self.match("epl", "2", -90, "Уже сыгранный")
        self.night = self.match("nhl", "3", 332, "Монреаль")
        self.next_night = self.match("nhl", "4", 1772, "Торонто")
        self.hockey = self.match("khl", "5", 70, "Авангард")
        fixtures = {
            (self.today, "football"): [self.finished, self.football],
            (self.today, "nhl"): [self.night],
            (self.tomorrow, "nhl"): [self.next_night],
            (self.today, "khl"): [self.hockey],
        }
        self.bot.games = Mock(side_effect=lambda day, sport: (fixtures.get((day, sport), []), []))
        available = patch.object(telegram.Match, "available", lambda game: game.start > self.now)
        available.start()
        self.addCleanup(available.stop)
        routing = patch.object(telegram.bot_assistant, "route",
                               side_effect=AssertionError("Этот запрос должен работать без Qwen"))
        self.route = routing.start()
        self.addCleanup(routing.stop)

    def match(self, league, ident, minutes, home):
        return telegram.Match(league, ident, self.now + timedelta(minutes=minutes),
                              home, "Гости", "STATUS_SCHEDULED")

    def say(self, text, chat=1):
        self.bot.api.reset_mock()
        self.bot.ask_assistant(chat, chat, text, self.now)
        return "\n".join(call.kwargs.get("text", "") for call in self.bot.api.call_args_list)

    def test_schedule_carries_league_on_short_followup(self):
        first = self.say("Слушай а что у нас сегодня по НХЛ")
        self.assertIn("Монреаль", first)
        self.assertIn("03.12", first)
        self.assertNotIn("Халл", first)
        second = self.say("А завтра?")
        self.assertIn("Торонто", second)
        self.assertNotIn("Монреаль", second)
        self.assertIn("04.12", second)

    def test_today_or_tomorrow_prints_both_nights(self):
        answer = self.say("Просто скажи кто сегодня или завтра играет в НХЛ")
        for text in ("03.12", "Монреаль", "04.12", "Торонто"):
            self.assertIn(text, answer)

    def test_nearest_uses_now_then_understands_scope_correction(self):
        self.say("Что у нас сегодня по НХЛ?")
        answer = self.say("Какой ближайший матч по времени")
        self.assertIn("Монреаль", answer)
        self.assertNotIn("Торонто", answer)
        answer = self.say("Не обязательно НХЛ, любой матч")
        self.assertIn("Халл Сити", answer)
        for excluded in ("Авангард", "Монреаль", "Уже сыгранный"):
            self.assertNotIn(excluded, answer)

    def test_nearest_without_previous_league_searches_all_sports(self):
        self.say("Что у нас сегодня по НХЛ?", chat=2)
        answer = self.say("Какой следующий матч сегодня?", chat=1)
        self.assertIn("Халл Сити", answer)
        self.assertNotIn("Монреаль", answer)

    def test_marks_use_journal_and_keep_untracked_match_neutral(self):
        self.say("Покажи расписание сегодня")
        row = dict(league="epl", match_id="1", outcome="loss", label="ТМ 3,5")
        with patch.object(bet_trial, "statistics_view",
                          return_value=bet_trial.StatisticsView([row], "", [], "0%")):
            answer = self.say("Отметь галочкой и крестиком, какие исходы зашли")
        self.assertRegex(answer, r"❌ 02\.12.*Халл Сити.*ТМ 3,5")
        self.assertRegex(answer, r"— 03\.12.*Монреаль")

    def test_totals_followup_reads_exact_market_block(self):
        report = ("<b>⚽ Тоталы</b>\nТБ 2,5 — 52,4%.\n\n"
                  "<b>⏱ Первый тайм</b>\nТБ 0,5 — 73,5%.")
        self.assertEqual(self.bot.explain_report("А что по тоталу?", report, []),
                         "⚽ Тоталы\nТБ 2,5 — 52,4%.")
        self.assertIn("73,5%", self.bot.explain_report("Тотал в первом тайме?", report, []))

    def test_route_can_delegate_to_local_model(self):
        self.route.side_effect = None
        self.route.return_value = {"action": "chat", "sport": "all", "day": "",
                                   "teams": [], "reply": "Привет!"}
        self.assertEqual(self.say("Привет, как дела?"), "Привет!")
        self.route.assert_called_once()

    def test_signal_thresholds_and_compact_reply(self):
        accepted = bet_trial.Pick("H", "Победа хозяев", "1.65", .68, .122)
        rejected = (
            bet_trial.Pick("A", "Мало вероятности", "2.00", .64, .28),
            bet_trial.Pick("D", "Низкий кэф", "1.64", .75, .23),
            bet_trial.Pick("total_under_2.5", "Мало EV", "1.65", .65, .0725),
        )
        self.assertIsNone(telegram.bot_assistant.signal_match(rejected))
        self.assertEqual(telegram.bot_assistant.signal_match((*rejected, accepted)), accepted)
        self.bot.game_analysis = Mock(return_value=("Разбор", None, [*rejected, accepted]))
        self.bot.scan_signals(1, self.today, ["football"])
        sent = self.bot.api.call_args.kwargs
        self.assertIn("Победа хозяев · 1,65", sent["text"])
        self.assertNotIn("Мало EV", sent["text"])
        self.assertEqual(sent["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
                         f"{self.football.start.date()}/epl/1")
        self.assertTrue(telegram.bot_assistant.wants_signal_scan("Какие есть сигналы на сегодня?"))
