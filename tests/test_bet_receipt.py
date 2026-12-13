from datetime import datetime
from dataclasses import replace
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from sports_analysis.journals import bet_receipt as receipt
from sports_analysis.journals.bet_trial import MSK


class CouponVisionTests(TestCase):
    def test_open_coupon_ignores_background_and_strips_broadcast_suffix(self):
        rows = ["В игре 100 ₽ > 204 ₽", "Тоттенхэм — Фулхэм",
                "Возможный выигрыш", "178 ₽", "Ставка 100 ₽",
                "Металлург Магнитогорск - СКА (Трансляция: ...",
                "Хоккей · Основное время Сегодня в 17:00",
                "Победитель: Металлург Магнитогорск 1.78"]
        (coupon,), errors = receipt.parse_receipts(rows)
        self.assertEqual(errors, ())
        self.assertEqual((coupon.away, coupon.market), ("СКА", "H"))
        start = datetime(2026, 12, 3, 17, tzinfo=MSK)
        self.assertTrue(receipt.fixture_matches(coupon, "17:00 МСК · Металлург Мг — СКА", "khl",
                                                start, start.replace(hour=9)))

    def test_vision_validates_period_and_payout_and_recovers_failed_ocr(self):
        row = dict(home="Автомобилист", away="Трактор", sport="Хоккей", period="Основное время",
                   market="Фора: 2 1.5", kickoff="Сегодня в 17:00", odds="1.40", stake="100", payout="140")
        for bad in (row | {"payout": "148"}, row | {"period": "С овертаймом"}):
            with self.assertRaises(ValueError):
                receipt.parse_vision({"coupons": [bad]})
        ocr = ["Автомобилист — Трактор", "Хоккей · Основное время Сегодня в 17:00", "Фора: 2 1.5 1.40"]
        missing_market = [row | {"market": ""}]
        (recovered,) = receipt.parse_vision(missing_market, text=ocr)
        self.assertEqual(recovered.market, "handicap_away_1.5")
        with self.assertRaises(ValueError):
            receipt.parse_vision(missing_market, text=["СКА — Трактор", *ocr[1:]])
        visual = receipt.parse_vision({"coupons": [row]})
        with (patch.object(receipt, "ocr_receipts", side_effect=ValueError("Шум")),
              patch.object(receipt, "vision_receipts", return_value=visual)):
            (coupon,), errors = receipt.read_receipts(b"\x89PNG\r\n\x1a\n")
        self.assertEqual((coupon.market, coupon.odds, errors), ("handicap_away_1.5", Decimal("1.40"), ()))

    def test_vision_replaces_unmatched_ocr_only_with_a_matching_fixture(self):
        parsed = receipt.Receipt("Металлург", "СКА", "H", Decimal("1.78"), Decimal("100"),
                                 "Сегодня в 17:00", "хоккей")
        corrected = replace(parsed, home="Металлург Магнитогорск")
        with (patch.object(receipt, "ocr_receipts", return_value=((parsed,), ())),
              patch.object(receipt, "vision_receipts", return_value=(corrected,))):
            image = b"\x89PNG\r\n\x1a\n"
            self.assertEqual(receipt.read_receipts(image, verify_fixture=lambda r: r == corrected),
                             ((corrected,), ()))
            self.assertEqual(receipt.read_receipts(image, verify_fixture=lambda r: False), ((parsed,), ()))


class ExpressValueTests(TestCase):
    def test_exact_price_and_unconfirmed_ev(self):
        self.assertEqual(receipt.coupon_leg_ev("handicap_home_1.5", "1.12", .87), Decimal("-.0256"))
        self.assertEqual(receipt.coupon_leg_ev("H", "1.50", .70), Decimal(".05"))
        self.assertIsNone(receipt.coupon_leg_ev("handicap_away_1", "1.65", .68))
        self.assertIsNone(receipt.coupon_leg_ev("H", "1.65", -1))

    def test_draft_rejected_but_placed_coupon_can_be_logged(self):
        from types import SimpleNamespace
        from sports_analysis.telegram import telegram_bot as telegram

        now = datetime(2026, 12, 10, 12, tzinfo=MSK)
        leg = SimpleNamespace(market="H", odds=Decimal("1.12"))
        row = dict(league="ucl", match_id="1", kickoff=now.replace(hour=21).isoformat(),
                   title="Арсенал — Реал", probability=.87)
        coupon = SimpleNamespace(legs=[leg], odds=Decimal("1.12"), stake=Decimal("100"), draft=True)
        with (patch.object(receipt, "matching_pick_row", return_value=row),
              patch.object(telegram.bet_trial, "remember_express", return_value=42) as save):
            text, markup = telegram.Bot.express_confirmation(None, 1, 1, coupon, now)
            self.assertIn("не проходит фильтр", text)
            self.assertEqual(markup, {})
            save.assert_not_called()
            coupon.draft = False
            text, markup = telegram.Bot.express_confirmation(None, 1, 1, coupon, now)
            self.assertIn("не проходит фильтр", text)
            self.assertEqual(markup["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
                             "receipt_express:42")
