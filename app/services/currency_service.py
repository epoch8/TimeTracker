"""
Exchange rates by date: entered by hand or, when an administrator has chosen a central bank, fetched from it.

A rate is how much of the quote currency one unit of the base currency costs, so an amount is always multiplied
by it. Without a rate nothing is converted: amounts are never taken one to one.
"""

import logging
import re
import threading
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache, partial
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, NamedTuple, Optional, Set, Tuple

import requests
from flask_babel import gettext as _
from flask_sqlalchemy.pagination import Pagination
from sqlalchemy import and_, delete, insert, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app import db
from app.integrations import frankfurter
from app.models import Settings
from app.models.currency import ExchangeRate, ensure_currency, parse_rate, short_rate
from app.utils.cache import get_cache
from app.utils.invoice_currency import clean_currency_code, normalize_currency_code, round_money
from app.utils.timezone import now_in_app_timezone

logger = logging.getLogger(__name__)

MANUAL_SOURCE = "manual"
BANK_CODE = re.compile(r"[A-Z]{2,10}")

# A bank does not publish every day. Its last rate stands for a later day only within this gap
MAX_GAP = timedelta(days=7)
# After so many days the bank has surely published everything it had for a day
SETTLED_AFTER = timedelta(days=3)
# An entered rate is compared with the nearest rate of the pair, to notice a slip in the decimal point
COMPARE_WITHIN = timedelta(days=30)
USUAL_CHANGE = Decimal("0.10")
# Seconds during which the answer of the bank for a pair and day is remembered, also that it has no rate
ASK_AGAIN_AFTER = 600


class RateNotFound(ValueError):
    """There is no exchange rate for this pair and day, so a person has to enter it."""


class FoundRate(NamedTuple):
    """An exchange rate, the day the bank published it, and whether a person entered it."""

    rate: Decimal
    published_on: Optional[date]
    manual: bool


SavedRates = Dict[Tuple[FrozenSet[str], date], List[ExchangeRate]]

# Held while fetched rates of a report are saved
_saving = threading.Lock()


def _refused(error: str, field: str, message: str) -> Dict[str, Any]:
    return {"success": False, "error": error, "field": field, "message": message}


def _pair_condition(base: str, quote: str):
    """Match the rates of a pair, whichever way round they were entered."""
    return or_(
        and_(ExchangeRate.base_code == base, ExchangeRate.quote_code == quote),
        and_(ExchangeRate.base_code == quote, ExchangeRate.quote_code == base),
    )


def _rate_from(row: ExchangeRate, base: str) -> Decimal:
    """Return the rate of a row for one unit of ``base``."""
    return row.rate if row.base_code == base else 1 / row.rate


def _best_first(rows: Iterable[ExchangeRate], base: str) -> List[ExchangeRate]:
    """Sort the rates of a pair and day: entered ones first, then those in the direction asked for."""
    return sorted(rows, key=lambda row: (not row.is_manual, row.base_code != base))


def _usable(rows: Iterable[ExchangeRate], base: str, bank: Optional[str]) -> Optional[FoundRate]:
    """Return the rate of the first usable row. With ``bank``, a rate that another bank published does not count."""
    for row in rows:
        if row.rate > 0 and (row.is_manual or bank in (None, row.source)):
            return FoundRate(_rate_from(row, base), row.published_on, row.is_manual)
    return None


class CurrencyService:
    """Service for currency conversion and exchange rate management"""

    EXCHANGE_API_URL = "https://api.exchangerate.host"  # Free API
    # Keyless exchangerate.host-compatible endpoint (ECB reference rates, dated).
    # Exchange rates by AllRatesToday - https://allratestoday.com
    ECB_FALLBACK_API_URL = "https://allratestoday.com/api/compat/exchangerate-host"

    @staticmethod
    def today() -> date:
        """Return the current day in the time zone of the application."""
        return now_in_app_timezone().date()

    @staticmethod
    def convert(
        amount: Decimal, from_currency: str, to_currency: str, conversion_date: Optional[date] = None
    ) -> Decimal:
        """Convert an amount at the rate of a day and round it to cents. Raise RateNotFound when there is no rate."""
        day = conversion_date or CurrencyService.today()
        found = CurrencyService.find_rate(from_currency, to_currency, day)
        if found is None:
            raise RateNotFound(f"No exchange rate for {from_currency}/{to_currency} on {day}")
        return round_money(amount * found.rate)

    @staticmethod
    def find_rate(base: str, quote: str, day: date, ask_bank: bool = True, again: bool = False) -> Optional[FoundRate]:
        """Return how much ``quote`` one ``base`` costs on a day, or None when a person has to enter the rate.

        An entered rate wins over the bank. A rate that is fetched is saved without a commit, unless it is of an
        earlier day and the bank may still publish one for this day. Fetching may take some seconds, so call this
        before changing anything in the database, or without ``ask_bank`` to look at saved rates only. With
        ``again`` the bank is asked even if it answered a moment ago.
        """
        base, quote = normalize_currency_code(base), normalize_currency_code(quote)
        if not base or not quote:
            return None
        if base == quote:
            return FoundRate(Decimal(1), None, False)
        if day > CurrencyService.today():
            return None
        stored = CurrencyService._stored_rate(base, quote, day)
        settings = Settings.get_settings()
        bank, pivot = settings.exchange_rate_provider, settings.exchange_rate_pivot
        return CurrencyService._entered_or_of_bank(
            base,
            quote,
            stored,
            pivot if bank else None,
            lambda pairs: CurrencyService._bank_rates(pairs, day, bank, ask_bank, again),
        )

    @staticmethod
    def find_rates(wanted: Iterable[Tuple[str, date]], quote: str) -> Dict[Tuple[str, date], FoundRate]:
        """``find_rate`` for the currencies and days of a report; one without a rate is not in the answer.

        One query reads the saved rates. The bank is asked for all days of a currency at once, and its rates are saved
        in a transaction of their own: a page that only shows a total changes nothing else. Asking may take some
        seconds, so call this while nothing is changed or locked.
        """
        first, today = date(1900, 1, 1), CurrencyService.today()
        wanted = {(code, day) for code, day in wanted if normalize_currency_code(code) and first <= day <= today}
        if not wanted:
            return {}
        settings = Settings.get_settings()
        bank, pivot = settings.exchange_rate_provider, settings.exchange_rate_pivot
        codes, days = {quote, *(code for code, _day in wanted)}, {day for _code, day in wanted}
        saved = CurrencyService._rates_of_period(codes | {pivot} if pivot else codes, min(days), max(days))
        missing: Dict[str, Set[date]] = defaultdict(set)

        def stored(base: str, other: str, day: date, source: Optional[str] = None) -> Optional[FoundRate]:
            return _usable(_best_first(saved[frozenset((base, other)), day], base), base, source)

        # Besides answering, it notes in ``missing`` the days for which the bank has to be asked
        def bank_rates(day: date, pairs: List[Tuple[str, str]]) -> Optional[List[FoundRate]]:
            rates = {pair: stored(*pair, day, bank) for pair in pairs}
            for base, other in pairs:
                if not rates[base, other]:
                    missing[other if base == pivot else base].add(day)
            found = [rate for rate in rates.values() if rate]
            return found if len(found) == len(pairs) else None

        def find(code: str, day: date) -> Optional[FoundRate]:
            known = stored(code, quote, day)
            return CurrencyService._entered_or_of_bank(
                code, quote, known, pivot if bank else None, partial(bank_rates, day)
            )

        rates = {pair: find(*pair) for pair in wanted}
        if missing:
            CurrencyService._fetch_missing(missing, saved, bank, pivot)
            rates = {pair: find(*pair) for pair in wanted}
        return {pair: rate for pair, rate in rates.items() if rate}

    @staticmethod
    def save_manual_rate(
        base: str,
        quote: str,
        day: Optional[date],
        rate: Any,
        replace: bool = False,
        confirmed: bool = False,
        source: str = MANUAL_SOURCE,
    ) -> Dict[str, Any]:
        """Save a rate that a person entered, without a commit.

        A pair has one rate a day, whichever way round it is entered: ``replace`` allows to correct it. A rate far
        from the nearest known one is refused until it is ``confirmed``.

        Returns a dict with ``success`` and ``message``, and ``rate`` (the row) or ``error`` and ``field``. The
        error is ``invalid``, ``exists`` or ``unusual``.
        """
        base, quote = normalize_currency_code(base), normalize_currency_code(quote)
        refusal = (
            CurrencyService._wrong_pair(base, quote)
            or CurrencyService._wrong_day(day)
            or CurrencyService._wrong_rate(rate)
        )
        if refusal:
            return refusal
        rows = CurrencyService._rates_of_day(base, quote, day, lock=True)
        if rows and not replace:
            return CurrencyService._already_saved(rows[0])
        nearest = None if confirmed else CurrencyService.unusual_change(base, quote, day, parse_rate(rate))
        if nearest:
            message = _("This differs by more than 10%% from the rate of %(day)s: %(rate)s.", **nearest)
            return _refused("unusual", "rate", message)
        return CurrencyService._save(rows, base, quote, day, parse_rate(rate), source)

    @staticmethod
    def update_rate(
        row: ExchangeRate, rate: Any = None, day: Optional[date] = None, source: Optional[str] = None
    ) -> Dict[str, Any]:
        """Correct a saved rate, which makes it an entered one. No commit; the result is as in save_manual_rate."""
        db.session.refresh(row, with_for_update=True)
        rate, day = row.rate if rate is None else rate, day or row.date
        refusal = CurrencyService._wrong_day(day) or CurrencyService._wrong_rate(rate)
        if refusal:
            return refusal
        rows = CurrencyService._rates_of_day(row.base_code, row.quote_code, day, lock=True)
        others = [other for other in rows if other != row]
        if others:
            return CurrencyService._already_saved(others[0])
        return CurrencyService._save(
            [row], row.base_code, row.quote_code, day, parse_rate(rate), source or MANUAL_SOURCE
        )

    @staticmethod
    def look_up(base: str, quote: str, day: Optional[date]) -> Dict[str, Any]:
        """Find the rate of a day, asking the bank when it is not saved. No commit; errors as in save_manual_rate."""
        base, quote = normalize_currency_code(base), normalize_currency_code(quote)
        refusal = CurrencyService._wrong_pair(base, quote) or CurrencyService._wrong_day(day)
        if refusal:
            return refusal
        found = CurrencyService.find_rate(base, quote, day, again=True)
        if found is None:
            message = _("The bank has no rate for this day yet, or the source did not answer. Enter the rate by hand.")
            return _refused("invalid", "rate", message)
        text = f"1 {base} = {short_rate(found.rate)} {quote}"
        if found.manual:
            return {"success": True, "message": _("Entered by hand: %(rate)s", rate=text)}
        published_on = found.published_on or day
        message = _("Rate of the bank of %(day)s: %(rate)s", day=published_on.isoformat(), rate=text)
        if published_on != day and CurrencyService._is_fresh(day):
            message += ". " + _("It is not saved: the bank may still publish one for the day you asked for.")
        return {"success": True, "message": message}

    @staticmethod
    def list_rates(page: int = 1, per_page: int = 50) -> Pagination:
        """Return a page of the saved rates, the latest day first."""
        query = ExchangeRate.query.order_by(ExchangeRate.date.desc(), ExchangeRate.base_code, ExchangeRate.quote_code)
        return query.paginate(page=page, per_page=per_page, error_out=False)

    @staticmethod
    def choose_bank(code: str) -> Dict[str, Any]:
        """Set the central bank whose rates are fetched; an empty code turns fetching off. No commit."""
        code = (code or "").strip().upper()
        settings = Settings.get_settings()
        if not code:
            settings.exchange_rate_provider = settings.exchange_rate_pivot = None
            return {"success": True, "message": _("Rates are no longer fetched. Enter them by hand.")}
        pivot = frankfurter.fetch_bank_currency(code) if BANK_CODE.fullmatch(code) else None
        if not pivot:
            message = _("The source does not list this bank or did not answer. Check the code and try again.")
            return _refused("invalid", "bank", message)
        settings.exchange_rate_provider, settings.exchange_rate_pivot = code, pivot
        return {"success": True, "message": _("Missing rates are now fetched from %(bank)s.", bank=code)}

    @staticmethod
    def fetch_exchange_rate(base_currency: str, quote_currency: str, rate_date: date = None) -> Optional[Decimal]:
        """Fetch exchange rate from external API. Not used for conversion: see find_rate."""
        if not rate_date:
            rate_date = date.today()

        try:
            # Try primary API (exchangerate.host), then the keyless ECB fallback
            params = {"base": base_currency, "symbols": quote_currency}

            for api_url in (CurrencyService.EXCHANGE_API_URL, CurrencyService.ECB_FALLBACK_API_URL):
                try:
                    response = requests.get(f"{api_url}/{rate_date}", params=params, timeout=10)
                except requests.RequestException as e:
                    logger.warning(f"Exchange rate request to {api_url} failed: {e}")
                    continue
                if response.status_code == 200:
                    data = response.json()
                    if data.get("success") and quote_currency in data.get("rates", {}):
                        rate = Decimal(str(data["rates"][quote_currency]))
                        return rate

        except Exception as e:
            logger.error(f"Error fetching exchange rate: {e}")

        return None

    @staticmethod
    def get_historical_rates(base_currency: str, quote_currency: str, start_date: date, end_date: date) -> list:
        """Get historical exchange rates for a date range"""
        rates = (
            ExchangeRate.query.filter(
                ExchangeRate.base_code == base_currency,
                ExchangeRate.quote_code == quote_currency,
                ExchangeRate.date >= start_date,
                ExchangeRate.date <= end_date,
            )
            .order_by(ExchangeRate.date.asc())
            .all()
        )

        return [{"date": rate.date.isoformat(), "rate": float(rate.rate), "source": rate.source} for rate in rates]

    @staticmethod
    def _entered_or_of_bank(
        base: str,
        quote: str,
        stored: Optional[FoundRate],
        pivot: Optional[str],
        bank_rates: Callable[[List[Tuple[str, str]]], Optional[List[FoundRate]]],
    ) -> Optional[FoundRate]:
        """Choose the rate of a pair: the ``stored`` one if a person entered it or no bank is used, else the bank's.

        ``bank_rates`` gives the rates of pairs with ``pivot``, the currency of the bank.
        """
        if not pivot or (stored and stored.manual):
            return stored
        if pivot in (base, quote):
            found = bank_rates([(base, quote)])
            return found[0] if found else None
        # Rates have few digits, so two rates of the bank are divided instead of asking for a third one
        found = bank_rates([(base, pivot), (quote, pivot)])
        if not found:
            return None
        base_rate, quote_rate = found
        published = [leg.published_on for leg in (base_rate, quote_rate) if leg.published_on]
        return FoundRate(
            base_rate.rate / quote_rate.rate, min(published, default=None), base_rate.manual or quote_rate.manual
        )

    @staticmethod
    def _rates_of_period(codes: Set[str], start: date, end: date) -> SavedRates:
        """Return the saved rates between any two of the currencies, by pair and day."""
        rows = ExchangeRate.query.filter(
            ExchangeRate.base_code.in_(codes), ExchangeRate.quote_code.in_(codes), ExchangeRate.date.between(start, end)
        )
        saved: SavedRates = defaultdict(list)
        for row in rows:
            saved[frozenset((row.base_code, row.quote_code)), row.date].append(row)
        return saved

    @staticmethod
    def _rates_of_day(base: str, quote: str, day: date, lock: bool = False) -> List[ExchangeRate]:
        """Return the saved rates of a pair for a day: entered ones first, then those in the direction asked for.

        ``lock`` is for rows that are about to be written: it waits for a request that is changing them and reads
        what that request saved.
        """
        query = ExchangeRate.query.filter(_pair_condition(base, quote), ExchangeRate.date == day)
        if lock:
            query = query.with_for_update().populate_existing()
        return _best_first(query, base)

    @staticmethod
    def _stored_rate(base: str, quote: str, day: date, bank: Optional[str] = None) -> Optional[FoundRate]:
        """Return the saved rate of a day. With ``bank``, a rate that another bank published does not count."""
        return _usable(CurrencyService._rates_of_day(base, quote, day), base, bank)

    @staticmethod
    def _wrong_pair(base: Optional[str], quote: Optional[str]) -> Optional[Dict[str, Any]]:
        for field, code in (("base_code", base), ("quote_code", quote)):
            try:
                known = clean_currency_code(code)
            except ValueError:
                known = None
            if not known:
                return _refused("invalid", field, _("Enter the three letters of a currency, for example USD."))
        if quote == base:
            return _refused("invalid", "quote_code", _("Enter another currency than the first one."))
        return None

    @staticmethod
    def _wrong_day(day: Optional[date]) -> Optional[Dict[str, Any]]:
        # A year that is typed only in part is a year like 0020
        if not day or day.year < 1900:
            return _refused("invalid", "date", _("Enter a date."))
        if day > CurrencyService.today():
            return _refused("invalid", "date", _("The date is in the future: its rate is not known yet."))
        return None

    @staticmethod
    def _wrong_rate(rate: Any) -> Optional[Dict[str, Any]]:
        if parse_rate(rate) is None:
            return _refused("invalid", "rate", _("Enter a number greater than 0 and below 10,000,000,000."))
        return None

    @staticmethod
    def _already_saved(row: ExchangeRate) -> Dict[str, Any]:
        message = _("There is already a rate for %(day)s: %(rate)s.", day=row.date.isoformat(), rate=row.text)
        return _refused("exists", "rate", message)

    @staticmethod
    def unusual_change(
        base: str, quote: str, day: date, rate: Decimal, ask_bank: bool = False
    ) -> Optional[Dict[str, str]]:
        """Return the nearest known rate of the pair, for one unit of ``base``, if the entered one is far from it.

        ``ask_bank`` when no rate is saved near the day: only before anything is held or written.
        """
        if day.year < 1900 or day > CurrencyService.today() + COMPARE_WITHIN:
            return None
        rows = ExchangeRate.query.filter(
            _pair_condition(base, quote),
            ExchangeRate.date.between(day - COMPARE_WITHIN, day + COMPARE_WITHIN),
            ExchangeRate.rate > 0,
        ).all()
        nearest = min(rows, key=lambda row: abs(row.date - day), default=None)
        if nearest:
            known, known_on = _rate_from(nearest, base), nearest.date
        else:
            # Both may be known in the currency of the bank
            found = CurrencyService.find_rate(base, quote, day, ask_bank)
            if found is None:
                return None
            known, known_on = found.rate, found.published_on or day
        # A saved rate is shown as it is, unless it is the other way round
        text = nearest.text if nearest and nearest.base_code == base else f"1 {base} = {short_rate(known)} {quote}"
        return {"day": known_on.isoformat(), "rate": text} if abs(rate / known - 1) > USUAL_CHANGE else None

    @staticmethod
    def _save(rows: List[ExchangeRate], base: str, quote: str, day: date, rate: Decimal, source: str) -> Dict[str, Any]:
        row = CurrencyService._write(rows, base, quote, day, rate, source, None)
        if row is None:
            message = _("Somebody saved a rate for this day at the same moment. Check it and try again.")
            return _refused("exists", "rate", message)
        return {"success": True, "message": _("Exchange rate saved: %(rate)s", rate=row.text), "rate": row}

    @staticmethod
    def _write(
        rows: List[ExchangeRate],
        base: str,
        quote: str,
        day: date,
        rate: Decimal,
        source: str,
        published_on: Optional[date],
    ) -> Optional[ExchangeRate]:
        """Write the rate over the given rows of the day, or add it. None if another request saved one just now.

        A failure undoes only this rate: the changes that the caller has not committed yet stay.
        """
        db.session.flush()
        try:
            with db.session.begin_nested():
                for extra in rows[1:]:
                    db.session.delete(extra)
                db.session.flush()
                ensure_currency(base)
                ensure_currency(quote)
                row = rows[0] if rows else ExchangeRate()
                row.base_code, row.quote_code, row.date = base, quote, day
                row.rate, row.source, row.published_on = rate, source, published_on
                db.session.add(row)
        except IntegrityError:
            return None
        return row

    @staticmethod
    def _bank_rates(
        pairs: List[Tuple[str, str]], day: date, bank: str, ask_bank: bool = True, again: bool = False
    ) -> Optional[List[FoundRate]]:
        """Return the rates of pairs with the currency of the bank: the saved ones, or fetch and save them.

        All are fetched before the first one is written, so that no row is held while the source answers. They are
        written in one order, so that two requests for the same rates do not wait for each other.
        """
        found = {pair: CurrencyService._stored_rate(*pair, day, bank) for pair in pairs}
        published = {}
        for pair in [pair for pair in pairs if not found[pair]]:
            published[pair] = CurrencyService._ask_bank(*pair, day, bank, again) if ask_bank else None
            if not published[pair]:
                return None
        for pair in sorted(published):
            found[pair] = CurrencyService._keep_rate(*pair, day, bank, published[pair])
        rates = [found[pair] for pair in pairs]
        return rates if all(rates) else None

    @staticmethod
    def _ask_bank(
        base: str, quote: str, day: date, bank: str, again: bool
    ) -> Optional[Tuple[str, str, frankfurter.PublishedRate]]:
        """``_fetch_rate`` once in some minutes: step 1 of an invoice looks for its rates at every change."""
        cache, key = get_cache(), f"exchange_rate:{bank}:{base}:{quote}:{day}"
        if again:
            cache.delete(key)
            cache.delete(frankfurter.SILENT_KEY)
        ask = partial(CurrencyService._fetch_rate, base, quote, day, partial(frankfurter.fetch_rate, bank))
        return CurrencyService._remembered(key, ask)

    @staticmethod
    def _remembered(key: str, ask: Callable[[], Any]) -> Any:
        """Return the answer of the bank, asking for it at most once in some minutes."""
        cache = get_cache()
        answer = cache.get(key)
        if answer is None:
            answer = (ask(),)
            # A failure of the source does not say that the bank has no rate
            if answer[0] or not cache.get(frankfurter.SILENT_KEY):
                cache.set(key, answer, ASK_AGAIN_AFTER)
        return answer[0]

    @staticmethod
    def _fetch_rate(
        base: str, quote: str, day: date, last_rate: Callable[[str, str, date], Optional[frankfurter.PublishedRate]]
    ) -> Optional[Tuple[str, str, frankfurter.PublishedRate]]:
        """Return the direction in which the bank publishes a pair and its rate, or None when it has none for the day.

        ``last_rate`` answers with the last rate that the bank published by a day.
        """
        one, other = base, quote
        published = last_rate(one, other, day)
        if published and published.rate < 1:
            # Banks publish the direction with the larger number; the other one is calculated and less exact
            one, other = quote, base
            published = last_rate(one, other, day)
        if not published or not CurrencyService._applies_to(
            day, published.published_on, partial(last_rate, one, other)
        ):
            return None
        return one, other, published

    @staticmethod
    def _fetch_days(
        base: str, quote: str, days: Set[date], bank: str
    ) -> Dict[date, Tuple[str, str, frankfurter.PublishedRate]]:
        """``_fetch_rate`` for many days with one question to the bank, or with two if it publishes the other direction."""
        # From a week before: _applies_to looks there
        start, end = min(days) - timedelta(days=7), max(days)

        # _remembered keeps the answer for some minutes, for the next opening of the page; lru_cache keeps it at hand
        # here, because it is looked at for every day
        @lru_cache(maxsize=None)
        def published(one: str, other: str) -> List[frankfurter.PublishedRate]:
            key = f"exchange_rates:{bank}:{one}:{other}:{start}:{end}"
            return CurrencyService._remembered(key, partial(frankfurter.fetch_rates, bank, one, other, start, end))

        def last_rate(one: str, other: str, day: date) -> Optional[frankfurter.PublishedRate]:
            return next((rate for rate in reversed(published(one, other)) if rate.published_on <= day), None)

        fetched = {day: CurrencyService._fetch_rate(base, quote, day, last_rate) for day in sorted(days)}
        return {day: rate for day, rate in fetched.items() if rate}

    @staticmethod
    def _fetch_missing(missing: Dict[str, Set[date]], saved: SavedRates, bank: str, pivot: str) -> None:
        """Ask the bank for the missing days of currencies, add its rates to ``saved`` and keep them."""
        # A saved rate tells in which direction the bank publishes a pair
        rows = [row for rows in saved.values() for row in rows if row.source == bank and row.base_code == pivot]
        turned = {row.quote_code for row in rows}
        new: List[Dict[str, Any]] = []
        outdated: List[int] = []
        for code, days in sorted(missing.items()):
            pair = (pivot, code) if code in turned else (code, pivot)
            for day, (one, other, published) in CurrencyService._fetch_days(*pair, days, bank).items():
                rate = {"base_code": one, "quote_code": other, "date": day, "source": bank, **published._asdict()}
                same_day = saved[frozenset(pair), day]
                if CurrencyService._is_settled(day, published.published_on):
                    new.append(rate)
                    # Those of another bank: this one was chosen later
                    outdated += [row.id for row in same_day]
                same_day.append(ExchangeRate(**rate))
        if new:
            CurrencyService._save_fetched(new, outdated)

    @staticmethod
    def _save_fetched(rates: List[Dict[str, Any]], outdated: List[int]) -> None:
        """Save rates of the bank instead of the outdated ones, or nothing if another request is doing the same."""
        # This takes a second database connection. Pages opened at once would take all of them and wait for each other,
        # so one saves at a time. The others show their total too, and what they fetched is saved at the next opening
        if not _saving.acquire(blocking=False):
            return
        try:
            with Session(db.engine) as session, session.begin():
                for code in sorted({rate[side] for rate in rates for side in ("base_code", "quote_code")}):
                    ensure_currency(code, session)
                of_a_bank = ExchangeRate.published_on.isnot(None)
                session.execute(delete(ExchangeRate).where(ExchangeRate.id.in_(outdated), of_a_bank))
                session.execute(insert(ExchangeRate), rates)
        except SQLAlchemyError as error:
            logger.warning("Fetched exchange rates were not saved: %s", type(error).__name__)
        finally:
            _saving.release()

    @staticmethod
    def _keep_rate(
        base: str, quote: str, day: date, bank: str, fetched: Tuple[str, str, frankfurter.PublishedRate]
    ) -> Optional[FoundRate]:
        """Save a fetched rate and return the rate of the pair."""
        one, other, published = fetched
        rows = CurrencyService._rates_of_day(one, other, day, lock=True)
        # A rate that was saved while the bank answered stays
        stored = CurrencyService._stored_rate(base, quote, day, bank)
        if stored:
            return stored
        if not CurrencyService._is_settled(day, published.published_on):
            # The bank may still publish a rate for this day, so the earlier one is used but not kept
            rate = published.rate if one == base else 1 / published.rate
            return FoundRate(rate, published.published_on, False)
        CurrencyService._write(rows, one, other, day, published.rate, bank, published.published_on)
        return CurrencyService._stored_rate(base, quote, day, bank)

    @staticmethod
    def _is_fresh(day: date) -> bool:
        """Tell whether the bank may still publish a rate for the day."""
        # The time zone in Settings moves today by a day at most, so an older day does not have to look there
        if day < date.today() - SETTLED_AFTER - timedelta(days=1):
            return False
        return CurrencyService.today() - day <= SETTLED_AFTER

    @staticmethod
    def _is_settled(day: date, published_on: date) -> bool:
        """Tell whether the rate stays the one of the day. If not, it is used but not saved."""
        return published_on == day or not CurrencyService._is_fresh(day)

    @staticmethod
    def _applies_to(
        day: date, published_on: date, last_rate_by: Callable[[date], Optional[frankfurter.PublishedRate]]
    ) -> bool:
        """Tell whether the last published rate is the rate of the day, and not one that is about to be replaced."""
        if published_on == day:
            return True
        if day - published_on > MAX_GAP:
            return False
        if not CurrencyService._is_fresh(day):
            return True
        # Banks have different days off. If this one published on the same weekday a week ago, today's rate is to come
        week_ago = day - timedelta(days=7)
        earlier = last_rate_by(week_ago)
        return earlier is not None and earlier.published_on != week_ago
