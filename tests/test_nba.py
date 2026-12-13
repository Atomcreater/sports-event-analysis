from datetime import date, datetime, timedelta
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from sports_analysis.telegram.analysis_cache import AnalysisCache
from sports_analysis.odds import espn_odds
from sports_analysis.journals import bet_trial
from sports_analysis.basketball import nba
from sports_analysis.telegram import telegram_bot as telegram


def event(start, status="STATUS_SCHEDULED", completed=False):
    teams = [{"homeAway": "home", "team": {"abbreviation": "GS"}, "score": "119"},
             {"homeAway": "away", "team": {"abbreviation": "BOS"}, "score": "117"}]
    stamp = start.isoformat()
    return {"id": "test", "date": stamp, "season": {"type": 2, "year": 2027},
            "competitions": [{"id": "test", "date": stamp, "competitors": teams,
                              "status": {"type": {"name": status, "completed": completed}}}]}


class NbaTests(TestCase):
    def test_calendar_keeps_moscow_next_night_and_exact_team_codes(self):
        day = date(2026, 12, 8)
        now = datetime(2026, 12, 8, 15, tzinfo=nba.MSK)
        match = event(now.replace(hour=3) + timedelta(days=1))
        with patch.object(nba, "scoreboard", return_value=[match]):
            [game] = nba.schedule(day, now=now)
        self.assertEqual(game.start.day, 9)
        self.assertEqual(game.day.day, 8)
        self.assertEqual(game.home_code, "GSW")

    def test_espn_two_way_and_journal_settle_full_score(self):
        quote = {"provider": {"name": "DraftKings"},
                 "moneyline": {"home": {"close": {"odds": "-125"}},
                               "away": {"close": {"odds": "+115"}}}}
        self.assertEqual(set(dict(espn_odds.draftkings_quotes({"odds": [quote]}, "close", two_way=True))), {"H", "A"})
        now = datetime(2026, 12, 8, 10, tzinfo=nba.MSK)
        game = event(now - timedelta(hours=5), "STATUS_FINAL_OT", True)
        row = {"league": "nba", "match_id": "test", "kickoff": game["date"]}
        with patch.object(nba, "scoreboard", return_value=[game]):
            _, result = bet_trial.match_update(row, now)
        self.assertEqual((result.home, result.away), (119, 117))
        self.assertEqual(bet_trial.settle("total_under_236", "1.90", 100, result)[:2], (0, "push"))
        self.assertEqual(bet_trial.settle("handicap_home_-1.5", "1.90", 100, result)[:2], (9000, "win"))

    def test_integer_lines_allow_push_and_half_lines_have_two_outcomes(self):
        inputs = (4.0, 225.0, 12.0, 18.0)
        self.assertLess(sum(nba.market_probability("total_under_225", *inputs)), 1.0)
        self.assertAlmostEqual(sum(nba.market_probability("total_under_225.5", *inputs)), 1.0)
        self.assertLess(sum(nba.market_probability("handicap_home_-4", *inputs)), 1.0)
        self.assertAlmostEqual(sum(nba.market_probability("handicap_home_-4.5", *inputs)), 1.0)
        self.assertAlmostEqual(sum(nba.market_probability("H", *inputs)), 1.0)
        self.assertAlmostEqual(sum(nba.market_probability("handicap_home_0", *inputs)), 1.0)

    def test_bot_match_card_uses_nba_without_querying_football(self):
        start = datetime.now(nba.MSK) + timedelta(hours=2)
        game = nba.parse_game(event(start))
        with TemporaryDirectory() as directory:
            with patch.object(telegram, "AnalysisCache"):
                bot = telegram.Bot("test")
            bot.analysis_cache = AnalysisCache(Path(directory) / "cache.sqlite3")
            model = {"margin": 8, "total": 230, "margin_sigma": 12, "total_sigma": 18,
                     "form": ["Форма"], "latest": "2026-12-06"}
            prices = {"H": 1.70, "total_over_222.5": 1.90, "handicap_home_1.5": 1.90}
            expanded = {"handicap_home_8.5": 1.45, "handicap_away_-8.5": 2.0,
                        "handicap_home_1.25": 2.0, "total_under_235": 2.0}
            with patch.object(nba, "forecast", return_value=model), \
                 patch.object(nba, "espn_prices", return_value=prices), \
                 patch.object(nba.fonbet_odds, "prematch_prices", return_value=expanded):
                text, pick, candidates = bot.game_analysis(game)
        self.assertIn("с овертаймом", text)
        self.assertEqual(pick, candidates[0])
        self.assertEqual({candidate.key for candidate in candidates},
                         {"H", "total_over_222.5", "handicap_home_1.5",
                          "handicap_home_8.5", "total_under_235"})
        self.assertIn("П1 · 1.70", text)
        self.assertIn("Фонбет", text)
        self.assertNotIn("1,25", text)
