"""Exchange rates of central banks from the public Frankfurter API (https://frankfurter.dev).

Only currency codes, the code of the bank and a date or a period are sent. The answer comes from another server, so
every value is checked before it is used. Whatever goes wrong, the caller gets None and a person enters the rate.
"""

import logging
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, NamedTuple, Optional

import requests

from app.models.currency import parse_rate
from app.utils.cache import get_cache
from app.utils.datetime_utils import parse_date
from app.utils.invoice_currency import clean_currency_code

logger = logging.getLogger(__name__)

API_URL = "https://api.frankfurter.dev/v2"
TIMEOUT_SECONDS = 5
# After a failure the source is not asked for a while: an invoice with several currencies waits for it only once
SILENT_KEY, SILENT_SECONDS = "exchange_rate_source_silent", 30


class PublishedRate(NamedTuple):
    """How much of the other currency one unit costs, and the day the bank published it."""

    rate: Decimal
    published_on: date


def _get_rows(path: str, params: Optional[Dict[str, str]] = None) -> list:
    """Return the objects of a list answer; an empty list when the source has none or does not answer."""
    if get_cache().get(SILENT_KEY):
        return []
    try:
        response = requests.get(f"{API_URL}/{path}", params=params, timeout=TIMEOUT_SECONDS, allow_redirects=False)
        if response.status_code != 200:
            logger.warning("Exchange rate source answered %s for %s", response.status_code, path)
            if response.status_code == 429 or response.status_code >= 500:
                get_cache().set(SILENT_KEY, True, SILENT_SECONDS)
            return []
        rows: Any = response.json(parse_float=Decimal)
    except (requests.RequestException, ValueError, ArithmeticError, RecursionError) as error:
        logger.warning("Exchange rate source failed for %s: %s", path, type(error).__name__)
        get_cache().set(SILENT_KEY, True, SILENT_SECONDS)
        return []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def fetch_rate(bank: str, base: str, quote: str, day: date) -> Optional[PublishedRate]:
    """Return the last rate that the bank published for the pair by that day."""
    return next(iter(_published_rates(bank, base, quote, day, {"date": day.isoformat()})), None)


def fetch_rates(bank: str, base: str, quote: str, start: date, end: date) -> List[PublishedRate]:
    """Return the rates that the bank published for the pair in a period, by day; before them the last earlier one."""
    period = {"from": start.isoformat(), "to": end.isoformat()}
    return sorted(_published_rates(bank, base, quote, end, period), key=lambda rate: rate.published_on)


def _published_rates(bank: str, base: str, quote: str, end: date, days: Dict[str, str]) -> List[PublishedRate]:
    """Ask for the rates of a pair and return the usable ones."""
    rates = []
    for row in _get_rows("rates", {"base": base, "quotes": quote, "providers": bank, **days}):
        rate, published_on = parse_rate(row.get("rate")), parse_date(str(row.get("date")), "%Y-%m-%d")
        if (row.get("base"), row.get("quote")) == (base, quote) and rate and published_on and published_on <= end:
            rates.append(PublishedRate(rate, published_on))
    return rates


def fetch_bank_currency(bank: str) -> Optional[str]:
    """Return the currency in which the bank publishes its rates; None for a bank that the source does not list."""
    for row in _get_rows("providers"):
        if row.get("key") == bank:
            try:
                return clean_currency_code(row.get("pivot_currency"))
            except ValueError:
                return None
    return None
