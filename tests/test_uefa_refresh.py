from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from sports_analysis.football import epl


class UefaRefreshTests(unittest.TestCase):
    def test_uefa_keeps_archive_and_uses_espn_if_primary_source_fails(self):
        comp = epl.COMPETITIONS["ucl"]
        start = datetime.now(timezone.utc) + timedelta(hours=5)
        day = start.astimezone(ZoneInfo(comp.timezone)).date()
        args = SimpleNamespace(league="ucl", kickoff=start, date=day, home="Home", away="Away")
        prior = epl.Match(day - timedelta(days=1), 2026, "Home", "Other", 2, 1,
                          None, None, None, None)
        with patch.object(epl, "download_results", side_effect=OSError), \
             patch.object(epl, "merge_recent_results", return_value=[prior]) as merge:
            self.assertEqual(epl.refresh_competition(args, [prior], comp), [prior])
            self.assertTrue(args.uefa_archive_fallback)
            merge.assert_called_once_with(args, [prior], comp)

    def test_domestic_league_keeps_primary_source_error(self):
        comp = epl.COMPETITIONS["bundesliga"]
        start = datetime.now(timezone.utc) + timedelta(hours=5)
        day = start.astimezone(ZoneInfo(comp.timezone)).date()
        args = SimpleNamespace(league="bundesliga", kickoff=start, date=day)
        with patch.object(epl, "download_results", side_effect=OSError), \
             patch.object(epl, "merge_recent_results") as merge:
            with self.assertRaises(OSError):
                epl.refresh_competition(args, [], comp)
            merge.assert_not_called()
