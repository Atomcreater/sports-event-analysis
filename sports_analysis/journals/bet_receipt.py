"""Локальное распознавание купонов и сверка с журналом."""
import base64
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from sports_analysis.journals import bet_trial
from sports_analysis.football.clubs import club_key
from sports_analysis.football.epl import market_label, total_line
from sports_analysis.odds.khl_odds import team_key as khl_team_key

OCR_SOURCE = Path(__file__).with_name("receipt_ocr.swift")
OCR_BINARY = bet_trial.DB.with_name("receipt-ocr")
MAX_IMAGE = 8 * 1024 * 1024
NUMBER = r"[0-9]+(?:[.,][0-9]+)?"
MONEY = r"([0-9][0-9 \u00a0\u202f]*(?:[.,][0-9]{1,2})?)\s*[₽Рр]"
DASH = r"\s+[-–—−]\s+"
ACTIVE = rf"^в игре\s+{MONEY}\s*[>›»→]"
KICKOFF = r"(?:сегодня|завтра|\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?)\s+(?:в\s+)?\d{1,2}:\d{2}"
VISION_MODEL = "qwen3-vl:2b-instruct"
VISION_FIELDS = ("home", "away", "sport", "period", "market", "kickoff", "odds", "stake", "payout")
VISION_SCHEMA = {
    "type": "object",
    "properties": {"coupons": {
        "type": "array",
        "maxItems": 6,
        "items": {
            "type": "object",
            "properties": {field: {"type": "string"} for field in VISION_FIELDS},
            "required": list(VISION_FIELDS),
            "additionalProperties": False,
        },
    }},
    "required": ["coupons"],
    "additionalProperties": False,
}



@dataclass(frozen=True)
class Receipt:
    home: str
    away: str
    market: str
    odds: Decimal
    stake: Decimal
    kickoff: str
    sport: str

    def summary(self):
        return (f"Ординар · {self.home} — {self.away}\n{market_label(self.market)}\n"
                f"Коэффициент {decimal_text(self.odds)} · Ставка {decimal_text(self.stake)} ₽"
                + (f"\nНачало по купону: {self.kickoff}" if self.kickoff else ""))


@dataclass(frozen=True)
class Express:
    legs: tuple[Receipt, ...]
    odds: Decimal
    stake: Decimal
    draft: bool

    def summary(self):
        lines = [f"Экспресс · {len(self.legs)}\nОбщий коэффициент {decimal_text(self.odds)} · Ставка {decimal_text(self.stake)} ₽"]
        for leg in self.legs:
            lines.append(f"{leg.home} — {leg.away} · {leg.kickoff}\n"
                         f"{market_label(leg.market)} · {decimal_text(leg.odds)}")
        return "\n\n".join(lines)


def decimal_text(value):
    return format(value.normalize(), "f").replace(".", ",")


def parse_number(value):
    return Decimal(re.sub(r"\s+", "", value).replace(",", "."))


def build_ocr():
    if OCR_BINARY.is_file() and OCR_BINARY.stat().st_mtime_ns >= OCR_SOURCE.stat().st_mtime_ns:
        return OCR_BINARY
    with TemporaryDirectory(prefix="receipt-build-", dir=OCR_BINARY.parent) as directory:
        output = Path(directory) / "receipt-ocr"
        subprocess.run(["/usr/bin/xcrun", "swiftc", "-module-cache-path", str(Path(directory) / "modules"),
                        str(OCR_SOURCE), "-o", str(output)],
                       capture_output=True, check=True, timeout=90)
        output.replace(OCR_BINARY)
    return OCR_BINARY


def ocr_rows(image, extension):
    with TemporaryDirectory(prefix="bet-receipt-") as directory:
        path = Path(directory) / ("receipt" + extension)
        path.write_bytes(image)
        cmd = [str(build_ocr()), str(path)]
        result = subprocess.run(cmd, capture_output=True, check=True, timeout=30)
        return text_rows(json.loads(result.stdout))


def ocr_receipts(image, extension):
    return parse_receipts(ocr_rows(image, extension))


def parse_vision(payload, *, text=()):
    receipts = []
    coupons = payload.get("coupons") if isinstance(payload, dict) else payload
    if not isinstance(coupons, list) or not 1 <= len(coupons) <= 6:
        raise ValueError("Модель зрения не вернула список купонов.")
    for fields in coupons:
        if not isinstance(fields, dict) or any(not isinstance(fields.get(k), str) for k in VISION_FIELDS):
            continue
        values = {key: fields[key].strip() for key in VISION_FIELDS}
        if (values["sport"].casefold() not in {"футбол", "хоккей"}
                or values["period"].casefold() != "основное время"
                or not re.fullmatch(KICKOFF, values["kickoff"], re.I)
                or any(not re.fullmatch(NUMBER, values[k]) for k in ("stake", "odds", "payout"))):
            continue
        stake, odds, payout = (parse_number(values[key]) for key in ("stake", "odds", "payout"))
        if (stake <= 0 or stake.as_tuple().exponent < -2 or abs(stake * odds - payout) > Decimal(".01")
                or any(not 1 < len(values[key]) <= 100 for key in ("home", "away"))):
            continue
        receipt = card(f"{values['home']} — {values['away']}", f"{values['market']} {values['odds']}",
                       f"{values['sport']} · {values['period']}", values["kickoff"], stake)
        if receipt is None:
            # Recover a missing market from OCR only when the same card agrees on fixture, time and price.
            matches = set()
            key = khl_team_key if values["sport"].casefold() == "хоккей" else club_key
            for known in ocr_cards(text, stake):
                if (known.sport == values["sport"].casefold() and known.odds == odds
                        and known.kickoff.casefold() == values["kickoff"].casefold()
                        and (key(known.home), key(known.away)) == (key(values["home"]), key(values["away"]))):
                    matches.add(known)
            if len(matches) == 1:
                receipt = matches.pop()
        if receipt and receipt not in receipts:
            receipts.append(receipt)
    if not receipts:
        raise ValueError("Модель зрения не смогла прочитать купон с проверяемыми полями.")
    return tuple(receipts)


def vision_image(image):
    extension = ".png" if image.startswith(b"\x89PNG") else ".jpeg"
    with TemporaryDirectory(prefix="vision-receipt-") as directory:
        source = Path(directory) / ("original" + extension)
        output = Path(directory) / ("scaled" + extension)
        source.write_bytes(image)
        try:
            subprocess.run(["/usr/bin/sips", "-Z", "1600", str(source), "--out", str(output)],
                           capture_output=True, check=True, timeout=10)
            return output.read_bytes()
        except (OSError, subprocess.SubprocessError):
            return image


def vision_receipts(image):
    from sports_analysis.telegram.bot_assistant import ollama_chat

    prompt = (
        "Extract placed single sports betting tickets visible in the screenshot. Prefer the foreground "
        "open detail sheet headed «Возможный выигрыш»; ignore dimmed cards behind it, chat messages, "
        "cash-out and balance. If there are multiple foreground sheets side by side, read each independently. "
        "Ignore accumulators (express bets), drafts, free bets, UI instructions and non-ruble stakes. "
        "Copy home and away names in screen order. Omit suffixes like (Трансляция: …). "
        "Copy sport, period and the complete market line in Russian, including the team after "
        "«Победитель:» or the side and sign after «Фора:». Copy labels such as «Тотал: Мен 3.5» in full. "
        "Copy match kickoff (not coupon placement time) e.g. Сегодня в 17:00. "
        "Copy odds, stake and possible payout as digit strings without currency or separators for thousands. "
        "For payout use only the number under «Возможный выигрыш», never the amount on a «Продать» button. "
        "Leave unreadable fields empty; never guess. Output only compact JSON with an array named coupons. "
        "Use these string fields in each item: " + ", ".join(VISION_FIELDS) + "."
    )
    payload = {"model": VISION_MODEL, "stream": False, "think": False, "format": VISION_SCHEMA,
               "options": {"temperature": 0, "num_ctx": 4096, "num_predict": 380},
               "messages": [{"role": "user", "content": prompt,
                             "images": [base64.b64encode(vision_image(image)).decode("ascii")]}]}
    content = ollama_chat(payload, timeout=120)["message"]["content"].strip()
    if fenced := re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, re.S | re.I):
        content = fenced[1]
    extracted = json.loads(content)
    try:
        return parse_vision(extracted)
    except ValueError:
        extension = ".png" if image.startswith(b"\x89PNG") else ".jpeg"
        return parse_vision(extracted, text=ocr_rows(image, extension))


def read_receipts(image, *, verify_fixture=None):
    if not image or len(image) > MAX_IMAGE:
        raise ValueError("Размер скриншота должен быть до 8 МБ.")
    if image.startswith(b"\xff\xd8\xff"):
        extension = ".jpeg"
    elif image.startswith(b"\x89PNG\r\n\x1a\n"):
        extension = ".png"
    else:
        raise ValueError("Пришли скриншот в JPEG или PNG.")
    ocr_error = None
    try:
        receipts, errors = ocr_receipts(image, extension)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        ocr_error = error
        receipts, errors = (), ()
    unmatched = (verify_fixture is not None and len(receipts) == 1
                 and isinstance(receipts[0], Receipt) and not verify_fixture(receipts[0]))
    if receipts and not errors and not unmatched:
        return receipts, errors
    try:
        visual = vision_receipts(image)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        if ocr_error is not None:
            raise ocr_error
        return receipts, errors
    if unmatched and not errors and len(visual) == 1 and verify_fixture(visual[0]):
        return visual, ()
    if receipts:
        # Keep the OCR result when the two readers disagree on an already parsed ticket.
        def identity(receipt):
            return (club_key(receipt.home), club_key(receipt.away), match_market(receipt.market),
                    receipt.kickoff.casefold(), receipt.odds, receipt.stake) if isinstance(receipt, Receipt) else None
        if not {identity(receipt) for receipt in receipts} <= {identity(receipt) for receipt in visual}:
            return receipts, errors
        if len(visual) <= len(receipts):
            return receipts, errors
    return visual, ()


def text_rows(boxes):
    rows = []
    for box in sorted(boxes, key=lambda item: -item["y"]):
        if rows and abs(rows[-1][0]["y"] - box["y"]) <= min(0.01, box["height"] * 0.6):
            rows[-1].append(box)
        else:
            rows.append([box])
    shared = any(re.search(r"лига\s+ставок", box["text"], re.I) for box in boxes)
    output = []
    for row in rows:
        ordered = sorted(row, key=lambda item: item["x"])
        joiner = " "
        if shared and len(ordered) == 2:
            left, right = ordered
            if (left["x"] < .4 and .55 < right["x"] < .78
                    and all(re.fullmatch(r"[А-Яа-яЁё][А-Яа-яЁё .-]+", box["text"]) for box in row)):
                joiner = " — "
        output.append(joiner.join(box["text"] for box in ordered).strip())
    return output


def split_market(text, context):
    text = text.casefold().replace("ё", "е").replace("−", "-")
    context = context.casefold().replace("ё", "е")
    half1 = r"(?:1[-й ]*|перв\w+\s+)тайм"
    half2 = r"(?:2[-й ]*|втор\w+\s+)тайм"
    if re.search(r"с овертаймом|с учетом овертайма|с буллитами|период|с учетом пенальти", context + " " + text):
        return None
    if re.search(half1, context + " " + text):
        period = "half1"
        text = re.sub(half1, "", text)
    elif re.search(half2, context + " " + text):
        period = "half2"
        text = re.sub(half2, "", text)
    else:
        period = None

    text = text.strip(" .:·")
    if period is None:
        if result := re.fullmatch(r"(?:исход\s*[:.]?\s*)?(п\s*[12]|ничья|х|x)", text):
            return {"п1": "H", "п2": "A", "ничья": "D", "х": "D", "x": "D"}[result[1].replace(" ", "")]
        if both := re.fullmatch(r"обе забьют\s*[:–-]?\s*(да|нет)", text):
            return "btts_yes" if both[1] == "да" else "btts_no"
        if handicap := re.fullmatch(rf"фора\s*[:.]?\s*(?:ком\.?\s*)?([12])\s*[:.]?\s*\(?([+-]?{NUMBER})\)?", text):
            side = "home" if handicap[1] == "1" else "away"
            key = f"handicap_{side}_{format(parse_number(handicap[2]).normalize(), 'f')}"
            return key if total_line(key) else None

    total = re.fullmatch(
        rf"(?:(инд\.?\s*)?тотал(?:\s+(желтых карточек|угловых))?"
        rf"(?:\s*ком\.?\s*([12]))?\s*[:.]?\s*(мен(?:ьше)?|бол(?:ьше)?)\.?\s*\(?({NUMBER})\)?"
        rf"|т([бм])\s*\(?({NUMBER})\)?)", text)
    if total is None:
        return None
    individual, stat, team, direction, line, short_direction, short_line = total.groups()
    if individual and not team or team and (period or stat) or stat and period:
        return None
    side = ({"1": "home", "2": "away"}[team] if team else
            {"желтых карточек": "yellow", "угловых": "corners"}.get(stat) or period or "total")
    direction = "under" if short_direction == "м" or (direction and direction.startswith("мен")) else "over"
    key = f"{side}_{direction}_{format(parse_number(line or short_line).normalize(), 'f')}"
    return key if total_line(key) else None


def parse_receipts(rows):
    if any(re.search(r"\bbet\s*boom\b", row, re.I) for row in rows):
        return (parse_betboom(rows),), ()
    details = [i for i, row in enumerate(rows) if re.fullmatch(r"возможный выигрыш", row, re.I)]
    if len(details) == 1 and any(re.fullmatch(rf"ставка\s*:?\s*{MONEY}", row, re.I)
                                 for row in rows[details[0]:]):
        return (parse_receipt(rows[details[0]:]),), ()
    starts = [i for i, row in enumerate(rows) if re.search(ACTIVE, row, re.I)]
    if not starts:
        return (parse_receipt(rows),), ()
    receipts, errors = [], []
    for number, (start, end) in enumerate(zip(starts, starts[1:] + [len(rows)]), 1):
        try:
            receipts.append(parse_receipt(rows[start:end]))
        except ValueError as error:
            errors.append(f"Купон {number}: {error}")
    return tuple(receipts), tuple(errors)


def card(teams_line, quote_line, context, date_line, stake):
    teams_line = re.sub(r"^(?:[^\w]+|[Vv]\s+)", "", teams_line)
    teams_line = re.sub(r"\s*\(\s*трансляция\b.*$", "", teams_line, flags=re.I)
    teams_line = re.sub(r"\s+\d+\s*:\s*\d+$", "", teams_line)
    teams = re.split(DASH, teams_line)
    quote = re.fullmatch(rf"(.+?)\s+({NUMBER})", quote_line)
    if len(teams) != 2 or not quote or not re.search(r"основное время|тайм", context, re.I):
        return None
    market = split_market(quote[1], context)
    if not market and re.fullmatch(r"основное время|(?:футбол|хоккей)\s*[^\w]+\s*основное время(?:\s+.*)?", context, re.I):
        if named := re.fullmatch(r"победитель\s*:\s*(.+)", quote[1], re.I):
            sides = [index for index, team in enumerate(teams) if club_key(team) == club_key(named[1])]
            if len(sides) == 1:
                market = ("H", "A")[sides[0]]
    odds = parse_number(quote[2])
    if not market or not 1 < odds < 1000 or odds.as_tuple().exponent < -3:
        return None
    kickoff = re.search(KICKOFF, date_line, re.I)
    sport = re.match(r"^(футбол|хоккей)\b", context, re.I)
    return Receipt(*teams, market, odds, stake, kickoff[0] if kickoff else "",
                   sport[1].casefold() if sport else "")


def ocr_cards(rows, stake):
    for teams, context, quote in zip(rows, rows[1:], rows[2:]):
        if receipt := card(teams, quote, context, context, stake):
            yield receipt
    for teams, context, kickoff, market, odds in zip(rows, rows[1:], rows[2:], rows[3:], rows[4:]):
        if not re.fullmatch(KICKOFF, kickoff, re.I) or not re.fullmatch(NUMBER, odds):
            continue
        if receipt := card(teams, f"{market} {odds}", context, kickoff, stake):
            yield receipt


def parse_betboom(rows):
    cards = []
    for market_row, home, away, time_row, money_row in zip(rows, rows[1:], rows[2:], rows[3:], rows[4:]):
        line = re.fullmatch(rf"\s*фора\s*:\s*(.+?)\s*\(([+-]?{NUMBER})\)\s+основное время", market_row, re.I)
        amount = re.fullmatch(rf"{MONEY}\s*[→>›»]\s*{MONEY}\s+({NUMBER})", money_row, re.I)
        kickoff = re.search(KICKOFF, time_row, re.I)
        if not (line and amount and kickoff and home and away):
            continue
        teams = [club_key(home), club_key(away)]
        selected = club_key(line[1])
        if selected not in teams or teams[0] == teams[1]:
            continue
        side = 1 + teams.index(selected)
        market = split_market(f"Фора: {side} {line[2]}", "Основное время")
        stake, payout, odds = map(parse_number, amount.groups())
        tolerance = Decimal("1") if payout == payout.to_integral_value() else Decimal("0.01")
        if market and stake > 0 and 1 < odds < 1000 and odds.as_tuple().exponent >= -3:
            if abs(stake * odds - payout) < tolerance:
                cards.append(Receipt(home, away, market, odds, stake, kickoff[0], ""))
    if len(cards) != 1:
        raise ValueError("Не удалось однозначно прочитать ординар BetBoom. Нужен полный купон с исходом, суммой и коэффициентом.")
    return cards[0]


def parse_express(rows):
    quote_row = next((i for i, row in enumerate(rows)
                      if re.search(r"общий (?:кэф|коэф\w*)\s*:", row, re.I)), None)
    if quote_row is None:
        raise ValueError("На купоне не виден общий коэффициент экспресса.")
    total = re.search(rf"общий (?:кэф|коэф\w*)\s*:\s*({NUMBER})", rows[quote_row], re.I)
    draft = any(re.search(r"ставка!", row, re.I) for row in rows)
    stake_pattern = rf"{MONEY}\s+ставка!" if draft else rf"ставка\s*:?\s*{MONEY}"
    amounts = {parse_number(match[1]) for row in rows if (match := re.fullmatch(stake_pattern, row, re.I))}
    if match := re.search(ACTIVE, rows[0], re.I):
        amounts.add(parse_number(match[1]))
    if not total or len(amounts) != 1 or next(iter(amounts)) <= 0:
        raise ValueError("Не удалось однозначно прочитать сумму и общий коэффициент экспресса.")
    stake, odds = next(iter(amounts)), parse_number(total[1])
    counts = [match.groups() for row in rows[:quote_row] if (match := re.fullmatch(r"(\d+) из (\d+)", row))]
    start = next((i + 1 for i, row in enumerate(rows[:quote_row]) if re.fullmatch(r"\d+ из \d+", row)), 0)
    placed_count = re.search(r"экспресс\s+(\d+)\s+исход", rows[quote_row], re.I)
    if counts and (len(counts) != 1 or counts[0][0] != counts[0][1]):
        raise ValueError("Пришли купон, в котором видны все выбранные исходы.")
    legs = []
    for i in range(start, quote_row - 2):
        upcoming = rows[i:i + 4]
        if len(upcoming) == 4:
            if leg := card(upcoming[0], upcoming[1], upcoming[2], upcoming[3], stake):
                if leg.kickoff:
                    legs.append(leg)
        if leg := card(upcoming[0], upcoming[2], upcoming[1], upcoming[1], stake):
            if leg.kickoff:
                legs.append(leg)
    legs = list(dict.fromkeys(legs))
    expected = int(counts[0][0]) if counts else int(placed_count[1]) if placed_count else len(legs)
    if not 2 <= len(legs) <= 12 or len(legs) != expected:
        raise ValueError("Не удалось прочитать все исходы экспресса. Пришли полный скриншот одного купона.")
    if not 1 < odds < 1_000_000 or odds.as_tuple().exponent < -3:
        raise ValueError("Не удалось прочитать общий коэффициент экспресса.")
    product = Decimal(1)
    for leg in legs:
        product *= leg.odds
    if abs(product - odds) > Decimal("0.01"):
        raise ValueError("Коэффициенты исходов расходятся с общим коэффициентом. Проверь скриншот экспресса.")
    for row in rows[quote_row:]:
        payout = re.fullmatch(rf"возможный выигрыш\s*:?\s*{MONEY}", row, re.I)
        if payout and abs(parse_number(payout[1]) - stake * odds) > Decimal("0.01"):
            raise ValueError("Сумма и общий коэффициент расходятся с возможной выплатой.")
    return Express(tuple(legs), odds, stake, draft)


def parse_receipt(rows):
    if any(re.match(r"^(система|фрибет)\b", row, re.I) for row in rows):
        raise ValueError("Поддерживаются ординары и денежные экспрессы.")
    if any(re.fullmatch(r"(?:ординар\s+)?экспресс(?:\s+система)?", row, re.I)
           or re.search(r"общий (?:кэф|коэф\w*)\s*:", row, re.I) for row in rows):
        return parse_express(rows)
    stakes = {parse_number(match[1]) for row in rows
              if (match := re.fullmatch(rf"ставка\s*:?\s*{MONEY}", row, re.I))}
    if rows and (match := re.search(ACTIVE, rows[0], re.I)):
        stakes.add(parse_number(match[1]))
    if len(stakes) != 1 or next(iter(stakes)) <= 0:
        raise ValueError("Не удалось однозначно прочитать сумму. Нужен скриншот с полем «Ставка».")

    stake = next(iter(stakes))
    receipts = {}
    for leg in ocr_cards(rows, stake):
        key = leg.home, leg.away, leg.market, leg.odds, leg.kickoff
        previous = receipts.get(key)
        if previous is not None and previous.sport and leg.sport and previous.sport != leg.sport:
            raise ValueError("На купоне неоднозначно указан вид спорта.")
        if previous is None or leg.sport:
            receipts[key] = leg
    if not receipts and any(re.search(r"лига\s+ставок", row, re.I) for row in rows):
        for i, (teams, quote) in enumerate(zip(rows, rows[1:])):
            details = re.fullmatch(rf"[^\w]*(.*?)\s+(основное время)\s+({NUMBER})", quote, re.I)
            if details is None:
                continue
            date_line = " ".join(rows[max(0, i - 4):i])
            if leg := card(teams, f"{details[1]} {details[3]}", details[2], date_line, stake):
                receipts[leg] = leg
    if len(receipts) != 1:
        raise ValueError("Не удалось однозначно прочитать матч, исход и коэффициент. Пришли полный скриншот одного купона.")
    receipt = next(iter(receipts.values()))
    for row in rows:
        if payout := re.fullmatch(rf"возможный выигрыш\s*:?\s*\+?\s*{MONEY}", row, re.I):
            if abs(parse_number(payout[1]) - receipt.stake * receipt.odds) > Decimal("0.01"):
                raise ValueError("Сумма и коэффициент расходятся с возможной выплатой. Проверь скриншот.")
    for i, row in enumerate(rows[:-1]):
        if re.fullmatch(r"возможный выигрыш", row, re.I):
            payout = re.fullmatch(MONEY, rows[i + 1])
            if payout and abs(parse_number(payout[1]) - receipt.stake * receipt.odds) > Decimal("0.01"):
                raise ValueError("Сумма и коэффициент расходятся с возможной выплатой. Проверь скриншот.")
    return receipt


def match_market(key):
    return total_line(key) or key


def receipt_kickoff(value, now, *, year=None):
    if not value:
        return None
    day, clock = re.split(r"\s+(?:в\s+)?", value.casefold())
    if day in {"сегодня", "завтра"}:
        selected = now.date() + timedelta(days=(day == "завтра"))
        parts = (selected.day, selected.month, selected.year)
    else:
        parts = tuple(map(int, re.split(r"[./]", day)))
        if len(parts) == 2:
            parts = (*parts, year or now.year)
    d, month, y = parts
    hour, minute = map(int, clock.split(":"))
    try:
        return datetime(y if y >= 100 else 2000 + y, month, d, hour, minute, tzinfo=bet_trial.MSK)
    except ValueError:
        return None


def kickoff_matches(value, kickoff, now):
    return receipt_kickoff(value, now, year=kickoff.year) == kickoff.replace(second=0, microsecond=0)


def fixture_matches(receipt, title, league, kickoff, now, *, identify_started=False):
    if receipt.sport and (league in {"nhl", "khl"}) != (receipt.sport == "хоккей"):
        return False
    kickoff = kickoff.astimezone(bet_trial.MSK)
    if identify_started and not receipt.kickoff:
        time_matches = kickoff.date() == now.date() and kickoff <= now
    else:
        time_matches = kickoff_matches(receipt.kickoff, kickoff, now)
    if not time_matches or (not identify_started and now >= kickoff):
        return False
    key = khl_team_key if league == "khl" else club_key
    teams = [key(receipt.home), key(receipt.away)]
    return [key(team) for team in re.split(DASH, title.partition(" · ")[2])] == teams


def matching_pick_row(chat, owner, receipt, now, path=bet_trial.DB, *, identify_started=False):
    if not bet_trial.START <= now.date() <= bet_trial.END:
        return None
    with bet_trial.journal(path) as db:
        rows = db.execute("SELECT id, title, market, kickoff, league, match_id, placed, probability FROM bets "
                          "WHERE chat=? AND owner=? ORDER BY id DESC", (chat, owner)).fetchall()
    matches = {}
    for row in rows:
        kickoff = datetime.fromisoformat(row["kickoff"])
        if not fixture_matches(receipt, row["title"], row["league"], kickoff, now,
                               identify_started=identify_started):
            continue
        if match_market(row["market"]) == match_market(receipt.market):
            fixture = row["league"], row["match_id"]
            if fixture not in matches or row["placed"]:
                matches[fixture] = row
    return next(iter(matches.values())) if len(matches) == 1 else None


def coupon_leg_ev(market, odds, probability):
    if probability is None or not 0 <= probability <= 1:
        return None
    line = total_line(market)
    if market in {"H", "D", "A", "btts_yes", "btts_no", "nba_reg_H"} or (
        line is not None and line[2] % 4 == 2
    ):
        return Decimal(str(probability)) * Decimal(odds) - 1
    # A single probability cannot describe a push or partial settlement.
    return None


def matching_pick(chat, owner, receipt, now, path=bet_trial.DB):
    row = matching_pick_row(chat, owner, receipt, now, path)
    return row["id"] if row is not None else None


def known_fixtures(chat, owner, receipt, now, path=bet_trial.DB):
    with bet_trial.journal(path) as db:
        rows = db.execute("""
            SELECT league, match_id, kickoff, title FROM bets WHERE chat=? AND owner=?
            UNION SELECT league, match_id, kickoff, title FROM express_legs WHERE chat=? AND owner=?
        """, (chat, owner, chat, owner)).fetchall()
    return {(row["league"], row["match_id"]): dict(row) for row in rows
            if fixture_matches(receipt, row["title"], row["league"],
                               datetime.fromisoformat(row["kickoff"]), now, identify_started=True)}
