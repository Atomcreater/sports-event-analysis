import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

from sports_analysis.telegram.telegram_bot import Bot, FOOTBALL_GROUP_BY_LEAGUE, LEAGUES


class FootballMenuTest(unittest.TestCase):
    def setUp(self):
        self.bot = object.__new__(Bot)
        self.bot.api = Mock()
        self.bot.football_games = Mock(return_value=(
            [SimpleNamespace(league=league) for league in ("epl", "fa-cup", "fa-cup", "rpl")], []
        ))
        self.day = date(2026, 12, 5)

    def labels(self):
        return [row[0]["text"] for row in self.bot.api.call_args.kwargs["reply_markup"]["inline_keyboard"]]

    def test_sums_league_and_cup(self):
        self.assertEqual(set(LEAGUES), set(FOOTBALL_GROUP_BY_LEAGUE))
        self.bot.send_football_groups(1, self.day)
        self.assertIn("Англия · 3", [label.split(" ", 1)[-1] for label in self.labels()])
        self.assertIn("🇷🇺 Россия · 1", self.labels())
        self.assertIn("🔵🟠🟢 Еврокубки · 0", self.labels())
        self.bot.send_leagues(1, self.day, "eng")
        self.assertEqual(self.labels(), ["АПЛ · 1", "Кубок Англии · 2", "‹ Страны и еврокубки"])

    def test_marks_incomplete_group(self):
        games, _ = self.bot.football_games.return_value
        self.bot.football_games.return_value = games[:1], ["Кубок Англии"]
        self.bot.send_football_groups(1, self.day)
        self.assertIn("Англия · ≥1", [label.split(" ", 1)[-1] for label in self.labels()])
