from dataclasses import replace
from datetime import date
from types import SimpleNamespace
import unittest

from sports_analysis.football import epl
from sports_analysis.football import football_corners


class FootballCornersTests(unittest.TestCase):
    def setUp(self):
        day = date(2026, 8, 1)
        self.strong = epl.Match(day, 2026, "Home", "Away", 0, 0, None, None, None, None,
                                corners=13, corner_counts=(10, 3))
        self.weak = replace(self.strong, home="Other Home", away="Other Away",
                            corners=5, corner_counts=(2, 3))

    def test_matchup_changes_total_distribution(self):
        history = [self.strong, self.weak] * 60
        strong = football_corners.total_distribution(history, "Home", "Away")
        weak = football_corners.total_distribution(history, "Other Home", "Other Away")
        self.assertAlmostEqual(sum(probability for _, probability in strong), 1)
        self.assertGreater(dict(strong)[13], dict(weak)[13])

    def test_match_on_prediction_date_cannot_change_forecast(self):
        args = SimpleNamespace(date=date(2026, 10, 1), home="Home", away="Away")
        history = [self.strong, self.weak] * 60
        future = replace(self.strong, day=args.date, corners=25, corner_counts=(20, 5))
        self.assertEqual(epl.additional_distributions(args, history)["corners"],
                         epl.additional_distributions(args, history + [future])["corners"])

    def test_csv_counts_keep_a_zero_and_require_both_sides(self):
        rows = [
            "Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,HC,AC",
            "E0,01/08/26,Home,Away,0,0,0,6",
            "E0,02/08/26,Other Home,Other Away,0,0,,6",
        ]
        complete, incomplete = epl.parse_matches(rows, 2026)
        self.assertEqual(complete.corner_counts, (0, 6))
        self.assertEqual(complete.corners, 6)
        self.assertIsNone(incomplete.corner_counts)
        self.assertEqual(football_corners.total_distribution([complete, incomplete], "Home", "Away"), [])
