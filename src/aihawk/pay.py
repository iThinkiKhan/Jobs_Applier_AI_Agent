"""Extract stated US base pay for the annual minimum in a workspace."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from decimal import Decimal

AMOUNT = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?[kK]?"
PERIOD = r"(?:(?:per|an?)[ \t]+|/[ \t]*)?(?P<period>annum|year(?:ly)?|yr|hour(?:ly)?|hrs?|month(?:ly)?|mos?|week(?:ly)?|wks?)\b"
LABEL = re.compile(r"\b(?:salary|(?:base|starting|annual|hourly|monthly|weekly)[ -]+(?:pay|compensation|wage|rate)|pay(?: range)?|wage(?: range)?|compensation(?: range)?|rate of pay|stipend)\b", re.IGNORECASE)
AMOUNTS = re.compile(
    rf"(?<![\w.,])(?P<currency>USD[ \t]*|US\$[ \t]*|\$[ \t]*)?(?P<low>{AMOUNT})(?!\w|[.,]\d)"
    rf"(?:[ \t]*(?:[-–—]|\bto\b)[ \t]*(?:USD[ \t]*|US\$[ \t]*|\$[ \t]*)?(?P<high>{AMOUNT})(?!\w|[.,]\d))?"
    rf"(?:[ \t]*{PERIOD})?",
    re.IGNORECASE,
)
HOURS = re.compile(r"\b(\d{1,2}(?:\.\d+)?)\s*(?:hours?|hrs?)(?:\s*[/–-]\s*|\s+(?:per|a)\s+|\s+)(?:work)?week\b", re.IGNORECASE)
FULL_TIME = re.compile(r"\bfull[ -]time\b", re.IGNORECASE)
PART_TIME = re.compile(r"\bpart[ -]time\b", re.IGNORECASE)
ADDITIONAL = re.compile(r"\b(?:bonus|commission|overtime|reimbursement|allowance|sign[ -]on|on[ -]target earnings|OTE|equity|total compensation)\b", re.IGNORECASE)
UP_TO = re.compile(r"\b(?:up to|maximum(?: of)?|as much as)\s*[:=]?\s*$", re.IGNORECASE)
TAG = re.compile(r"<[^>]+>")
BLOCK = re.compile(r"</?(?:li|p|div|tr|h[1-6]|br)\b[^>]*>", re.IGNORECASE)


def _amount(value: str, thousands: bool = False) -> Decimal:
    amount = Decimal(value.rstrip("kK").replace(",", ""))
    return amount * 1000 if value.lower().endswith("k") or (thousands and amount < 1000) else amount


@dataclass(frozen=True)
class Pay:
    low: Decimal | None
    ceiling: Decimal | None = None

    def below(self, floor: int) -> bool:
        return (self.low is not None and self.low < floor) or (self.ceiling is not None and self.ceiling < floor)

    def label(self) -> str:
        return f"${self.low:,.2f} annual base" if self.low is not None else "Pay unknown — review"


def plain_posting(description: str) -> str:
    return TAG.sub("", BLOCK.sub("\n", html.unescape(description))).replace("\xa0", " ")


def posting_pay(description: str) -> Pay:
    """The lowest stated annualized base pay, including a ceiling if only a ceiling is listed."""
    text = plain_posting(description)
    hours = min((Decimal(match[1]) for match in HOURS.finditer(text)), default=None)
    if hours is None and FULL_TIME.search(text) and not PART_TIME.search(text):
        hours = Decimal(40)
    lows = []
    ceilings = []
    preceding = ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        for match in AMOUNTS.finditer(line):
            raw_low, raw_high = match["low"], match["high"]
            before, after = line[:match.start()].rstrip(), line[match.end():].lstrip()
            pay_label = LABEL.search(before[-100:]) or LABEL.fullmatch(preceding.rstrip(": "))
            period = (match["period"] or "").lower()
            if not period and pay_label:
                period = next((unit for unit in ("hourly", "monthly", "weekly") if unit in pay_label[0].lower()), "")
            low = _amount(raw_low, bool(raw_high and raw_high.lower().endswith("k")))
            high = _amount(raw_high, raw_low.lower().endswith("k")) if raw_high else low
            if not match["currency"] and not pay_label:
                continue
            # Words immediately following a number can identify a benefit. A nearby pay label alone can be the heading.
            if ADDITIONAL.search(before[-65:]) or ADDITIONAL.match(after):
                continue
            if not period and (high < 10_000 or (not pay_label and (before or not match["currency"]))):
                continue
            if period.startswith(("hour", "hr")):
                if hours is None and PART_TIME.search(text):
                    ceilings.append(high * 2080)
                    continue
                factor = (hours * 52) if hours is not None else 2080
            elif period.startswith(("month", "mo")):
                factor = 12
            elif period.startswith(("week", "wk")):
                factor = 52
            else:
                factor = 1
            if low > 0 and high >= low:
                values = ceilings if not raw_high and UP_TO.search(before) else lows
                values.append(low * factor)
        preceding = line
    return Pay(min(lows, default=None), min(ceilings, default=None))
