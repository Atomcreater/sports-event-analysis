import json
from datetime import date
import unittest
from unittest.mock import patch

from sports_analysis.journals import bet_receipt
from sports_analysis.telegram import bot_assistant


class QwenConfigurationTests(unittest.TestCase):
    def test_text_routing_uses_local_schema(self):
        routed = {"action": "match", "sport": "football", "day": "", "teams": ["Челси", "Арсенал"], "reply": ""}
        with patch.object(bot_assistant, "ollama_chat",
                          return_value={"message": {"content": json.dumps(routed)}}) as call:
            self.assertEqual(bot_assistant.route("Прогноз на Челси и Арсенал", [], date(2026, 12, 7), ""), routed)
        (payload,), _ = call.call_args
        self.assertEqual(payload["model"], bot_assistant.MODEL)
        self.assertEqual(payload["format"]["properties"]["action"]["enum"], bot_assistant.INTENTS)

    def test_vision_uses_scaled_image_and_checks_values(self):
        fields = dict(home="Челси", away="Арсенал", sport="футбол", period="основное время",
                      market="Тотал: Мен 3.5", kickoff="Сегодня в 18:00", odds="1.75", stake="100", payout="175")
        response = {"message": {"content": json.dumps({"coupons": [fields]})}}
        with patch.object(bot_assistant, "ollama_chat", return_value=response) as call, \
             patch.object(bet_receipt, "vision_image", return_value=b"scaled"):
            (receipt,) = bet_receipt.vision_receipts(b"original")
        (payload,), kwargs = call.call_args
        self.assertEqual(payload["model"], bet_receipt.VISION_MODEL)
        self.assertEqual(payload["messages"][0]["images"], ["c2NhbGVk"])
        self.assertEqual(kwargs["timeout"], 120)
        self.assertEqual(receipt.market, "total_under_3.5")
        with self.assertRaises(ValueError):
            bet_receipt.parse_vision({"coupons": [fields | {"payout": "176"}]})

    def test_incomplete_vision_market_is_recovered_from_split_ocr_rows(self):
        fields = dict(home="Челси", away="Арсенал", sport="Футбол", period="Основное время",
                      market="Мен 3.5", kickoff="Сегодня в 18:00", odds="1.75", stake="100", payout="175")
        text = ["Челси — Арсенал", "Футбол • Основное время", "Сегодня в 18:00", "Тотал: Мен 3.5", "1.75"]
        (receipt,) = bet_receipt.parse_vision({"coupons": [fields]}, text=text)
        self.assertEqual(receipt.market, "total_under_3.5")
        with self.assertRaises(ValueError):
            bet_receipt.parse_vision({"coupons": [fields]}, text=[*text[:-1], "1.65"])
