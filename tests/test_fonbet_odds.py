import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from sports_analysis.odds.fonbet_odds import live_quotes, market_prices, prices_from_feed
from sports_analysis.telegram.telegram_bot import Match


class FonbetOddsTest(unittest.TestCase):
    def setUp(self):
        start = datetime(2026, 12, 5, 14, 30, tzinfo=timezone.utc)
        self.game = Match("rpl", "1", start, "Zenit St Petersburg", "Baltika", "STATUS_SCHEDULED")
        self.feed = {
            "sports": [{"id": 10, "tournamentInfoId": 144}],
            "events": [{"id": 20, "sportId": 10, "level": 1, "place": "line",
                        "team1": "Зенит", "team2": "Балтика", "startTime": int(start.timestamp())}],
            "customFactors": [{"e": 20, "factors": [
                {"f": 927, "p": -100, "v": 1.82}, {"f": 928, "p": 100, "v": 1.98},
                {"f": 930, "p": 250, "v": 1.95}, {"f": 931, "p": 250, "v": 1.85},
            ]}],
        }

    def test_reads_paired_full_match_markets(self):
        self.assertEqual(prices_from_feed(self.feed, self.game), {
            "handicap_home_-1": 1.82, "handicap_away_1": 1.98,
            "total_over_2.5": 1.95, "total_under_2.5": 1.85,
        })

    def test_discards_mismatched_pair_and_blocked_match(self):
        self.feed["customFactors"][0]["factors"][1]["p"] = -100
        self.assertEqual(set(prices_from_feed(self.feed, self.game)), {"total_over_2.5", "total_under_2.5"})
        self.feed["eventBlocks"] = [{"eventId": 20, "state": "blocked"}]
        self.assertEqual(prices_from_feed(self.feed, self.game), {})

    def test_discards_sub_event(self):
        self.feed["events"][0]["level"] = 2
        self.assertEqual(prices_from_feed(self.feed, self.game), {})

    def test_live_requires_matching_score_open_market_and_fresh_snapshot(self):
        game = replace(self.game, league="ucl", status="STATUS_SECOND_HALF")
        self.feed["sports"][0].update(tournamentInfoId=93, parentId=1)
        self.feed["events"][0]["place"] = "live"
        self.feed["eventMiscs"] = [{"id": 20, "score1": 1, "score2": 1}]
        self.feed["customFactors"][0]["factors"].extend([
            {"f": 921, "v": 2.45}, {"f": 922, "v": 3.2}, {"f": 923, "v": 2.6},
        ])
        stamp = game.start + timedelta(minutes=60)
        snapshot = self.feed, stamp
        quotes = live_quotes(snapshot, game, (1, 1), stamp, 45)
        self.assertIn(("H", 2.45, "Фонбет", stamp), quotes)
        self.assertIn(("D", 3.2, "Фонбет", stamp), quotes)
        self.assertIn(("total_under_2.5", 1.85, "Фонбет", stamp), quotes)
        self.assertFalse(live_quotes(snapshot, game, (2, 1), stamp, 45))
        self.assertFalse(live_quotes(snapshot, game, (1, 1), stamp + timedelta(seconds=46), 45))
        self.feed["eventBlocks"] = [{"eventId": 20}]
        self.assertFalse(live_quotes(snapshot, game, (1, 1), stamp, 45))

    def test_europa_league_requires_its_own_tournament(self):
        game = replace(self.game, league="uel", status="STATUS_SECOND_HALF")
        self.feed["sports"][0].update(tournamentInfoId=43, parentId=1)
        self.feed["events"][0]["place"] = "live"
        self.feed["eventMiscs"] = [{"id": 20, "score1": 0, "score2": 1}]
        stamp = game.start + timedelta(minutes=60)
        self.assertIn(("total_under_2.5", 1.85, "Фонбет", stamp),
                      live_quotes((self.feed, stamp), game, (0, 1), stamp, 45))
        self.assertEqual(live_quotes((self.feed, stamp), replace(game, league="ucl"), (0, 1), stamp, 45), [])

    def test_expanded_root_reads_alternates_and_keeps_periods_separate(self):
        self.feed["customFactors"][0]["factors"].extend([
            {"f": 989, "p": -200, "v": 2.45}, {"f": 991, "p": 200, "v": 1.65},
            {"f": 1739, "p": 350, "v": 2.1}, {"f": 1791, "p": 350, "v": 1.8},
            {"f": 921, "v": 2.45}, {"f": 922, "v": 3.2}, {"f": 923, "v": 2.6},
        ])
        self.feed["customFactors"].append({"e": 21, "factors": [
            {"f": 930, "p": 50, "v": 1.9}, {"f": 931, "p": 50, "v": 1.9},
        ]})
        prices = market_prices(self.feed, 20, expanded=True)
        self.assertEqual(prices["handicap_home_-2"], 2.45)
        self.assertEqual(prices["handicap_away_2"], 1.65)
        self.assertEqual(prices["total_under_3.5"], 1.8)
        self.assertEqual({key: prices[key] for key in "HDA"}, {"H": 2.45, "D": 3.2, "A": 2.6})
        self.assertNotIn("total_over_0.5", prices)

    def test_team_goal_totals_are_separate_and_require_a_valid_pair(self):
        self.feed["customFactors"][0]["factors"].extend([
            {"f": 1815, "p": 150, "v": 2.10}, {"f": 1816, "p": 150, "v": 1.70},
            {"f": 1873, "p": 100, "v": 1.70}, {"f": 1874, "p": 100, "v": 2.10},
            {"f": 1883, "p": 200, "v": 5.10}, {"f": 1884, "p": 250, "v": 1.12},
        ])
        prices = market_prices(self.feed, 20, expanded=True)
        self.assertEqual(prices["home_over_1.5"], 2.10)
        self.assertEqual(prices["home_under_1.5"], 1.70)
        self.assertEqual(prices["away_over_1"], 1.70)
        self.assertEqual(prices["away_under_1"], 2.10)
        self.assertNotIn("away_over_2", prices)
        self.assertNotIn("home_over_1.5", market_prices(self.feed, 20, expanded=True, two_way=True))
