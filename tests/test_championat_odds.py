import unittest
from datetime import datetime, timedelta

from sports_analysis.odds.championat_odds import MSK, prices_from_html
from sports_analysis.telegram.telegram_bot import Match


class ChampionatOddsTest(unittest.TestCase):
    def setUp(self):
        self.html = """
        <tr class="stat-results__row" data-played="0">
          <td>05.12.2026 &nbsp;17:30</td>
          <td><span class="table-item__name">Зенит</span>
              <span class="table-item__name">Балтика</span></td>
          <td><script type="application/json" class="js-results-table-rates-data">
             {"RU":{"f":"1.50","d":"4.50","s":"6.20"}}
          </script></td>
        </tr>"""
        self.start = datetime(2026, 12, 5, 17, 30, tzinfo=MSK)

    def match(self, home="Zenit St Petersburg", away="FC Baltika Kaliningrad", start=None):
        return Match("rpl", "1", start or self.start, home, away, "STATUS_SCHEDULED")

    def test_reads_three_outcomes(self):
        self.assertEqual(prices_from_html(self.html, self.match()), {"H": 1.5, "D": 4.5, "A": 6.2})

    def test_rejects_mismatched_and_played_rows(self):
        self.assertEqual(prices_from_html(self.html, self.match(start=self.start + timedelta(hours=1))), {})
        self.assertEqual(prices_from_html(self.html, self.match("Балтика", "Зенит")), {})
        self.assertEqual(prices_from_html(self.html.replace('played="0"', 'played="1"'), self.match()), {})

    def test_rejects_invalid_and_duplicate_quotes(self):
        self.assertEqual(prices_from_html(self.html.replace('"4.50"', '"NaN"'), self.match()), {})
        self.assertEqual(prices_from_html(self.html * 2, self.match()), {})
