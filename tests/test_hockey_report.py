from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from sports_analysis.hockey import nhl
from sports_analysis.hockey.hockey_report import hockey_report


class HockeyReportTests(TestCase):
    def test_nhl_backfills_an_incomplete_archive_from_daily_scoreboard(self):
        start = datetime(2026, 12, 8, 8, tzinfo=nhl.MSK)
        game = nhl.Result(start, 1, 2, (0, 7))
        old = nhl.Result(start - timedelta(days=3), 1, 2, (1, 0))
        raw_result = {
            "gameState": "OFF", "gameType": 2, "gameOutcome": {"lastPeriodType": "OT"},
            "homeTeam": {"id": 2, "score": 4}, "awayTeam": {"id": 8, "score": 3},
            "startTimeUTC": "2026-12-06T19:00:00Z",
        }
        same_day_game = dict(raw_result, startTimeUTC="2026-12-08T01:00:00Z")
        nhl.scoreboard_results.cache_clear()
        self.addCleanup(nhl.scoreboard_results.cache_clear)
        def fetch(url):
            games = [raw_result] if url.endswith("12-06") else [same_day_game] if url.endswith("12-07") else []
            return json.dumps({"games": games})
        with patch.object(nhl, "download", side_effect=fetch):
            archive = nhl.supplement_results(game, [old], 0)
        added = nhl.Result(datetime(2026, 12, 6, 22, tzinfo=nhl.MSK), 2, 8, (3, 3))
        self.assertEqual(archive, (old, added))

    def test_nhl_recent_margins_include_away_form_and_exclude_game_day(self):
        start = datetime(2026, 12, 8, tzinfo=timezone.utc)
        game = nhl.Result(start, 1, 2, (0, 7))
        previous = [
            nhl.Result(start - timedelta(days=3), 9, 1, (4, 1)),
            nhl.Result(start - timedelta(days=2), 2, 8, (5, 1)),
        ]
        rates = (3.0, 3.0)
        outcomes, _, home_minus, away_minus = nhl.probabilities(*rates)
        old_away = nhl.calibrated_away_margin(*rates, away_minus)
        h, a = nhl.spread_probabilities(game, [game, *previous],
                                         rates, outcomes, home_minus, away_minus)
        self.assertAlmostEqual(nhl.recent_margin_gap(game, [*previous, game]), -7)
        self.assertLess(h, home_minus)
        self.assertGreater(a, old_away)
        self.assertLessEqual(a, outcomes[2])

    def test_formats_no_pick_like_football_but_keeps_report_without_quotes(self):
        game = SimpleNamespace(available=lambda: True, title=lambda: "Калгари — Баффало",
                               home="Калгари", away="Баффало")
        forecast = {"rates": ((.373, .163, .464), .554, .231, .3), "league": "НХЛ",
                    "context": "", "form_label": None, "total_label": None}
        candidates = []
        with patch("sports_analysis.hockey.hockey_report.match_prices", return_value=({("away", 1.5): (1.23, "БК")}, "")):
            report = hockey_report(game, forecast, on_candidates=candidates.append)
            self.assertIn("Нет подходящей ставки.", report)
            self.assertIn("кэф 1.23", report)
        self.assertEqual(candidates, [[]])
        with patch("sports_analysis.hockey.hockey_report.match_prices", return_value=({}, "Линия временно недоступна.")):
            report = hockey_report(game, forecast)
        self.assertIn("Котировки для оценки недоступны", report)
        self.assertIn("Тотал 5,5", report)

    def test_lists_every_hockey_pick_and_preserves_first_choice(self):
        game = SimpleNamespace(available=lambda: True, title=lambda: "Калгари — Баффало",
                               home="Калгари", away="Баффало")
        forecast = {"rates": ((.373, .163, .464), .554, .231, .3), "league": "НХЛ",
                    "context": "", "form_label": None, "total_label": None}
        first, groups = [], []
        prices = {("away", 1.5): (1.55, "БК"), "over": (2.05, "БК")}
        with patch("sports_analysis.hockey.hockey_report.match_prices", return_value=(prices, "")):
            report = hockey_report(game, forecast, on_pick=first.append, on_candidates=groups.append)
        self.assertEqual(first[0], groups[0][0])
        self.assertEqual(len(groups[0]), 2)
        self.assertIn("1. Фора", report)
        self.assertIn("2. Тотал больше 5,5", report)
        self.assertIn("EV", report)

    def test_nhl_alternative_total_requires_regulation_price_and_ev(self):
        from sports_analysis.odds import khl_odds

        bundle = {"game": {"id": 1}, "league": {"id": 57},
                  "bookmakers": [{"name": "БК", "bets": [
                      {"name": "Over/Under", "values": [{"value": "Over 7.5", "odd": "4.00"}]},
                      {"name": "Over/Under (Reg Time)", "values": [
                          {"value": "Under 6.5", "odd": "1.85"},
                          {"value": "Under 7.5", "odd": "1.30"}]},
                  ]}]}
        prices = khl_odds.free_prices([bundle], 1, 57)
        self.assertNotIn("total_over_7.5", prices)
        self.assertEqual(prices["total_under_6.5"], (1.85, "БК"))
        game = SimpleNamespace(available=lambda: True, title=lambda: "Калгари — Баффало",
                               home="Калгари", away="Баффало")
        forecast = {"rates": ((.373, .163, .464), .554, .231, .3), "league": "НХЛ",
                    "context": "", "form_label": None, "total_label": "Elo и отдых",
                    "alternative_totals": {"total_over_6.5": .39, "total_under_6.5": .61,
                                           "total_over_7.5": .25, "total_under_7.5": .75}}
        picks = []
        with patch("sports_analysis.hockey.hockey_report.match_prices", return_value=(prices, "")):
            report = hockey_report(game, forecast, on_candidates=picks.extend)
        self.assertEqual([pick.key for pick in picks], ["total_under_6.5"])
        self.assertIn("6,5 · меньше", report)

    def test_quarter_lines_account_for_partial_settlement_and_rank_by_ev(self):
        from sports_analysis.journals.bet_trial import Result, settle
        from sports_analysis.hockey.hockey_report import eligible_picks, margin_distribution, quoted_hockey_markets

        base = {"rates": ((.50, .20, .30), .55, .28, .16),
                "total_rate": 5.85, "spread_rates": (3.10, 2.75)}
        prices = {"total_under_6.25": (2.1, "БК"), "total_under_7.5": (1.4, "БК"),
                  ("away", 2.25): (1.55, "БК"), ("home", -1.5): (4, "БК")}
        p, weights = quoted_hockey_markets(base, prices)
        self.assertAlmostEqual(p[("home", -1.5)], .28)
        odds = prices["total_under_6.25"][0]
        win, loss = weights["total_under_6.25"]
        predicted = win * (odds - 1) - loss
        direct = sum(probability * settle("total_under_6.25", odds, 1, Result(goals, 0))[0] / 100
                     for goals, probability in enumerate(nhl.distribution(base["total_rate"])))
        self.assertAlmostEqual(predicted, direct)
        away, loss = weights[("away", 2.25)]
        direct = sum(probability * settle("handicap_away_2.25", 1.55, 1, Result(margin, 0))[0] / 100
                     for margin, probability in margin_distribution(base["spread_rates"], *(
                         base["rates"][0], base["rates"][2], base["rates"][3])))
        # Per-rouble settlement rounds 0.275 ₽ up to 0.28 ₽.
        self.assertAlmostEqual(away * .55 - loss, direct, delta=.005)
        picks = eligible_picks(p, prices, weights)
        self.assertNotIn(("away", 2.25), {item[2] for item in picks})
        total = next(item for item in picks if item[2] == "total_under_6.25")
        self.assertAlmostEqual(total[0], predicted)

    def test_khl_provider_keeps_varied_regulation_lines(self):
        from sports_analysis.odds import khl_odds

        bundle = {"game": {"id": 9}, "league": {"id": 35},
                  "bookmakers": [{"name": "Проверка", "bets": [
                      {"name": "Asian Handicap (Reg Time)", "values": [
                          {"value": "Home -2.25", "odd": "2.32"}, {"value": "Away -2.25", "odd": "1.67"},
                          {"value": "Home +1.25", "odd": "1.81"}]},
                      {"name": "Over/Under (Reg Time)", "values": [
                          {"value": "Over 5.25", "odd": "1.95"}, {"value": "Under 6", "odd": "1.77"}]},
                      {"name": "Over/Under", "values": [{"value": "Over 7.5", "odd": "3.00"}]},
                  ]}]}
        prices = khl_odds.free_prices([bundle], 9, 35)
        self.assertEqual(set(prices), {("home", -2.25), ("away", 2.25), "total_over_5.25", "total_under_6"})

    def test_first_recommendation_prefers_ev_over_win_probability(self):
        from sports_analysis.hockey.hockey_report import best_pick

        p = {"under": .75, ("away", 2.5): .66}
        odds = {"under": (1.45, "БК"), ("away", 2.5): (1.75, "БК")}
        self.assertEqual(best_pick(p, odds), ("away", 2.5))
