from datetime import datetime, timedelta, timezone
import os
from dataclasses import replace
import unittest
from unittest.mock import patch

from sports_analysis.odds import bookmaker_odds
from sports_analysis.football import cup_model
from sports_analysis.telegram import telegram_bot as telegram


class ExtendedFootballMarketsTests(unittest.TestCase):
    def test_ucl_total_uses_squad_probability_for_ev_and_selection(self):
        game = replace(self.game, league="ucl")
        forecast = dict(self.forecast, squad_total={"total_over_3.5": .65, "total_under_3.5": .35})
        with patch.object(telegram.espn_odds, "football_prices", return_value=[("total_over_3.5", 1.8)]):
            priced = telegram.football_prices(game, forecast, False)
        [pick] = priced["candidates"]
        self.assertEqual(pick["probability"], .65)
        self.assertAlmostEqual(pick["expected_value"], .17)

    def test_ucl_league_rating_reaches_priced_outcomes_and_equivalent_spread(self):
        game = replace(self.game, league="ucl")
        forecast = dict(self.forecast, ucl_outcomes={"H": .6, "D": .25, "A": .15})
        with patch.object(telegram.espn_odds, "football_prices",
                          return_value=[("H", 2.0), ("handicap_home_-0.5", 2.0)]):
            priced = telegram.football_prices(game, forecast, False)
        candidates = {row["key"]: row["probability"] for row in priced["candidates"]}
        self.assertEqual(candidates, {"H": .6, "handicap_home_-0.5": .6})

    def test_ucl_large_favorite_spread_calibrates_both_sides_and_settlement(self):
        rates = (4.46, 0.56)
        keys = ("handicap_home_-1.5", "handicap_home_-2.5", "handicap_home_-3.5",
                "handicap_away_2.5", "total_over_3.5")
        quotes = [(key, 2.0, "", "") for key in keys]
        raw, _ = telegram.quoted_probabilities({}, quotes, *rates)
        ucl, settle = telegram.quoted_probabilities({}, quotes, *rates, league="ucl")
        favorite = "handicap_home_-2.5"
        self.assertLess(ucl[favorite], raw[favorite])
        self.assertGreaterEqual(ucl[favorite], ucl["handicap_home_-3.5"])
        self.assertAlmostEqual(ucl[favorite] + ucl["handicap_away_2.5"], 1.)
        self.assertEqual(settle[favorite], (ucl[favorite], 1 - ucl[favorite]))
        self.assertEqual(ucl["total_over_3.5"], raw["total_over_3.5"])

    def setUp(self):
        start = datetime.now(timezone.utc) + timedelta(hours=1)
        self.game = telegram.Match("epl", "1", start, "Arsenal", "Chelsea", "STATUS_SCHEDULED")
        self.forecast = {
            "rates": (2.1, 1.0), "home": "Arsenal", "away": "Chelsea", "details": [],
            "extra": {"half1": [(0, .2), (1, .2), (2, .6)], "corners": [(9, 1.0)]},
        }

    def test_cup_requires_league_evidence_from_current_season_for_signals(self):
        game = replace(self.game, league="fa-cup")
        day = game.start.date().replace(month=12, day=7)
        cup_match = cup_model.Result(day - timedelta(days=7), "Arsenal", "Chelsea", 3, 0)
        old_league = replace(cup_match, day=day - timedelta(days=300), tier=1)
        current_league = replace(old_league, day=day - timedelta(days=30))
        with patch.object(telegram.espn_odds, "football_prices", return_value=[("H", 4.0)]):
            with patch.object(cup_model, "history", return_value=[old_league, cup_match]):
                forecast = telegram.cup_forecast(game, day)
                self.assertEqual(forecast["missing_cup_tiers"], ["Arsenal", "Chelsea"])
                priced = telegram.football_prices(game, forecast, False)
                self.assertEqual(priced["candidates"], [])
                self.assertTrue(priced["available"])
            with patch.object(cup_model, "history", return_value=[current_league, cup_match]):
                forecast = telegram.cup_forecast(game, day)
                self.assertEqual(forecast["missing_cup_tiers"], [])
                priced = telegram.football_prices(game, forecast, False)
                self.assertEqual([row["key"] for row in priced["candidates"]], ["H"])

    def test_expanded_line_supplements_espn_and_preserves_outcome_blend(self):
        espn = [("H", 1.8), ("D", 4.1), ("A", 4.5)]
        extended = [
            ("home_over_1.5", 2.4, "Book <A>", None),
            ("btts_yes", 2.1, "Book B", None),
            ("half1_over_1.5", 2.0, "Book B", None),
            ("half2_over_1.5", 5.0, "Book B", None),
            ("corners_over_8.5", 2.0, "Book B", None),
            ("yellow_over_3.5", 2.0, "Book B", None),
            ("H", 99.0, "Paid line", None),
        ]
        with patch.dict(os.environ, {"ODDS_API_KEY": "fixture"}), \
             patch.object(telegram.espn_odds, "football_prices", return_value=espn), \
             patch.object(telegram, "fetch_totals", return_value=extended) as fetch:
            basic = telegram.football_prices(self.game, self.forecast, False)
            fetch.assert_not_called()
            expanded = telegram.football_prices(self.game, self.forecast, True)
            self.assertTrue(fetch.call_args.kwargs["extras_only"])
            self.assertFalse(fetch.call_args.kwargs["include_cards"])
        self.assertEqual(expanded["mixed_outcomes"], basic["mixed_outcomes"])
        keys = {row["key"] for row in expanded["candidates"]}
        self.assertIn("home_over_1.5", keys)
        self.assertIn("btts_yes", keys)
        self.assertNotIn("half1_over_1.5", keys)
        self.assertNotIn("corners_over_8.5", keys)
        self.assertNotIn("half2_over_1.5", keys)
        self.assertNotIn("yellow_over_3.5", keys)
        report = telegram.format_football_markets(self.game, expanded["market_groups"], [])
        self.assertIn("60.0% · кэф 2.00 · Book B · EV +20.0%", report)
        self.assertIn("Book &lt;A&gt;", report)
        self.assertIn("нет данных модели · кэф 5.00", report)
        self.assertIn("нет котировки", report)

    def test_market_card_uses_alternates_and_drops_quarter_handicaps(self):
        with patch.object(telegram.espn_odds, "football_prices", return_value=[]), \
             patch.object(telegram.fonbet_odds, "football_prices", return_value={
                 "total_under_5.5": 2.0, "handicap_home_1": 2.0,
                 "handicap_home_1.25": 2.0,
             }), patch.object(telegram, "the_odds_football_prices", return_value=({}, {}, [])):
            priced = telegram.football_prices(self.game, self.forecast, True)
        self.assertEqual({pick["key"] for pick in priced["candidates"]},
                         {"total_under_5.5", "handicap_home_1"})
        quoted = {label for _, rows in priced["market_groups"] for label, _, price, _, _ in rows if price}
        self.assertEqual(quoted, {telegram.market_label("total_under_5.5"),
                                  telegram.market_label("handicap_home_1")})

    def test_missing_extended_feed_keeps_existing_line(self):
        with patch.dict(os.environ, {"ODDS_API_KEY": "fixture"}), \
             patch.object(telegram.espn_odds, "football_prices", return_value=[("H", 1.1)]), \
             patch.object(telegram, "fetch_totals", side_effect=OSError):
            priced = telegram.football_prices(self.game, self.forecast, True)
        report = telegram.format_report(self.game, self.forecast, None, priced["notices"], priced["available"])
        self.assertIn("Нет подходящей ставки.", report)
        self.assertIn("Расширенная линия", report)
        self.assertIn("1.10", report)

    def test_paid_http_request_only_contains_expanded_markets(self):
        event = {"id": "test", "home_team": "Arsenal", "away_team": "Chelsea",
                 "commence_time": self.game.start.isoformat(), "bookmakers": []}
        with patch.dict(os.environ, {"ODDS_API_KEY": "fixture"}), \
             patch.object(bookmaker_odds, "request_json", side_effect=[[event], event]) as request:
            telegram.the_odds_football_prices(self.game)
        self.assertEqual(request.call_count, 2)
        self.assertTrue(request.call_args_list[0].args[0].endswith("/events"))
        url, params = request.call_args.args
        self.assertTrue(url.endswith("/events/test/odds"))
        self.assertEqual(set(params["markets"].split(",")), {
            "team_totals", "alternate_team_totals", "btts", "totals_h1", "alternate_totals_h1",
            "totals_h2", "alternate_totals_h2", "alternate_totals_corners",
            "alternate_spreads", "alternate_totals",
        })

    def test_rpl_keeps_free_reserves_when_espn_has_no_line(self):
        game = replace(self.game, league="rpl")
        with patch.dict(os.environ, {"ODDS_API_KEY": "fixture"}), \
             patch.object(telegram.espn_odds, "football_prices", return_value=[]), \
             patch.object(telegram.championat_odds, "football_prices", return_value={"H": 1.8, "D": 4.1, "A": 4.5}), \
             patch.object(telegram.fonbet_odds, "football_prices", return_value={"total_over_2.5": 1.9}), \
             patch.object(telegram, "fetch_totals") as paid:
            result = telegram.football_prices(game, self.forecast, False)
        paid.assert_not_called()
        self.assertEqual(len(result["available"]), 4)
        self.assertIn("Коэффициенты 1X2 · Чемпионат.", result["notices"])
        self.assertIn("Основные форы и тоталы · Фонбет.", result["notices"])

    def test_ucl_total_calibration_is_used_for_ev_and_scoped_to_35(self):
        game = replace(self.game, league="ucl")
        base = telegram.probabilities(*self.forecast["rates"])
        adjusted = telegram.prematch_probabilities("ucl", *self.forecast["rates"])
        self.assertLess(adjusted["total_under_3.5"], base["total_under_3.5"])
        self.assertAlmostEqual(adjusted["total_under_3.5"] + adjusted["total_over_3.5"], 1)
        self.assertEqual({key for key in base if base[key] != adjusted[key]},
                         {"total_under_3.5", "total_over_3.5"})
        price = 2.2
        with patch.object(telegram.espn_odds, "football_prices",
                          return_value=[("total_under_3.5", price)]):
            priced = telegram.football_prices(game, self.forecast, False)
        [pick] = priced["candidates"]
        self.assertAlmostEqual(pick["probability"], adjusted["total_under_3.5"])
        self.assertAlmostEqual(pick["expected_value"], adjusted["total_under_3.5"] * price - 1)
        self.assertEqual(telegram.prematch_probabilities("uel", *self.forecast["rates"]), base)

    def test_match_card_shows_all_passing_options_in_rank_order(self):
        rows = [
            {"key": "H", "label": "П1", "odds": "2.00", "probability": .60, "expected_value": .2},
            {"key": "home_over_1.5", "label": "ИТ хозяев", "odds": "1.70",
             "probability": .70, "expected_value": .19},
            {"key": "btts_yes", "label": "ОБЗ", "odds": "1.80", "probability": .70, "expected_value": .26},
        ]
        with patch.object(telegram, "AnalysisCache"):
            bot = telegram.Bot("test")
        bot.analysis_cache.get.return_value = {"candidates": rows, "notices": [], "available": []}
        with patch.object(bot, "saved_forecast", return_value=self.forecast):
            text, first, candidates = bot.game_analysis(self.game)
        self.assertEqual([p.key for p in candidates], ["btts_yes", "home_over_1.5", "H"])
        self.assertEqual(first, candidates[0])
        self.assertLess(text.index("1. ОБЗ"), text.index("2. ИТ хозяев"))
        self.assertIn("3. П1 · кэф 2,00 · вероятность модели 60,0% · EV +20,0%", text)
        self.assertIn("<blockquote><b>🎯 Рекомендованные ставки</b>", telegram.style_match_report(text))

    def test_long_report_reaches_telegram_in_multiple_messages(self):
        with patch.object(telegram, "AnalysisCache"):
            bot = telegram.Bot("test")
        with patch.object(bot, "api") as api:
            text = "<b>Матч</b>\n\n<b>🎯 Рекомендованные ставки</b>\n" + "\n".join(
                f"{i}. " + "ставка " * 10 for i in range(1, 100))
            bot.send_match_report(1, text, reply_markup={"inline_keyboard": []})
        self.assertGreater(api.call_count, 1)
        self.assertIn("99. ставка", api.call_args.kwargs["text"])
        self.assertIn("reply_markup", api.call_args.kwargs)
        for call in api.call_args_list:
            self.assertLessEqual(len(call.kwargs["text"].encode("utf-16-le")) // 2, 4096)
