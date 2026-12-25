"""Rates of the central bank chosen by an administrator. The answers of the source are stubbed."""

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

import pytest
import requests

from app import db
from app.integrations import frankfurter
from app.models import ExchangeRate, Settings
from app.services.currency_service import CurrencyService
from app.services.invoice_fx_service import TypedRate
from app.utils.cache import get_cache

pytestmark = [pytest.mark.integration, pytest.mark.invoices]

FRIDAY, SATURDAY = date(2026, 12, 18), date(2026, 12, 19)
MONDAY, TUESDAY = date(2026, 12, 21), date(2026, 12, 22)
WEEK = timedelta(days=7)


@pytest.fixture(autouse=True)
def tuesday(time_freezer):
    """Today is Tuesday, 22 December 2026."""
    time_freezer("2026-12-22 12:00:00")
    get_cache().clear()


@pytest.fixture
def source(monkeypatch):
    """Stand in for the source: like the real one, it answers with the last rate published by the date asked for."""
    fake = SimpleNamespace(
        calls=[],
        published={"USD": {FRIDAY: 2.5857}, "EUR": {FRIDAY: 2.7688}},
        banks=[{"key": "NBG", "pivot_currency": "GEL"}, {"key": "ECB", "pivot_currency": "EUR"}],
    )

    def get(url, params=None, **options):
        fake.calls.append((url, params, options))
        rows = fake.banks
        if params:
            base, quote, asked = params["base"], params["quotes"], date.fromisoformat(params["date"])
            days = fake.published.get(quote if base == "GEL" else base, {})
            day = max((d for d in days if d <= asked), default=None)
            rate = days.get(day) and (days[day] if quote == "GEL" else round(1 / days[day], 5))
            rows = [{"date": day.isoformat(), "base": base, "quote": quote, "rate": rate}] if day else []
        return SimpleNamespace(status_code=200, json=lambda **kwargs: rows)

    monkeypatch.setattr(frankfurter.requests, "get", get)
    return fake


def _use_bank():
    settings = Settings.get_settings()
    settings.exchange_rate_provider, settings.exchange_rate_pivot = "NBG", "GEL"
    db.session.commit()


def test_cross_rate_goes_through_the_currency_of_the_bank(app, source):
    _use_bank()

    # The ready-made EUR/USD rate has five digits and would give 1070.80
    assert CurrencyService.convert(Decimal("1000"), "EUR", "USD", FRIDAY) == Decimal("1070.81")
    assert CurrencyService.convert(Decimal("270"), "GEL", "USD", FRIDAY) == Decimal("104.42")

    # Both pairs are saved, so the second conversion asked nothing. Only codes, the bank and the date are sent
    assert [params for _url, params, _options in source.calls] == [
        {"base": code, "quotes": "GEL", "providers": "NBG", "date": "2026-12-18"} for code in ("EUR", "USD")
    ]
    assert {url for url, _params, _options in source.calls} == {"https://api.frankfurter.dev/v2/rates"}
    assert all(options == {"timeout": 5, "allow_redirects": False} for _url, _params, options in source.calls)
    # A slip in the decimal point is noticed too, although nobody has saved a rate of this pair
    assert CurrencyService.save_manual_rate("EUR", "USD", FRIDAY, "10.7")["error"] == "unusual"


@pytest.mark.parametrize(
    "bank_on, day, published, expected, calls, kept",
    [
        (False, FRIDAY, {FRIDAY: 2.5857}, None, 0, 0),
        # The bank does not publish on Mondays: the rate of Saturday applies. It may still publish one, so it is not kept
        (True, MONDAY, {SATURDAY - WEEK: 2.58, SATURDAY: 2.5851}, SATURDAY, 2, 0),
        # It published last Tuesday, so the rate of this Tuesday is still to come
        (True, TUESDAY, {TUESDAY - WEEK: 2.57, SATURDAY: 2.5851}, None, 2, 0),
        (True, date(2026, 12, 13), {date(2026, 12, 12): 2.58}, date(2026, 12, 12), 1, 1),
        (True, date(2026, 12, 13), {date(2026, 12, 5): 2.58}, None, 1, 0),
        (True, TUESDAY + timedelta(days=1), {TUESDAY: 2.58}, None, 0, 0),
    ],
    ids=["bank off", "usual day off", "not published yet", "past day off", "too old", "tomorrow"],
)
def test_which_rate_of_the_bank_applies_to_a_day(app, source, bank_on, day, published, expected, calls, kept):
    if bank_on:
        _use_bank()
    source.published = {"USD": published}

    found = CurrencyService.find_rate("USD", "GEL", day)

    assert (found and found.published_on) == expected
    # What the bank answered is remembered for some minutes, also that it has no rate
    assert CurrencyService.find_rate("USD", "GEL", day) == found
    # A slip in the decimal point is noticed as well when the rate it differs from is not saved
    assert (TypedRate("25.857", "USD").check("USD", "GEL", day) is None) == (found is not None)
    assert len(source.calls) == calls
    assert [(row.date, row.published_on) for row in ExchangeRate.query] == [(day, expected)] * kept


def _row(**changes):
    return [{"date": "2026-12-18", "base": "USD", "quote": "GEL", "rate": 2.5857, **changes}]


@pytest.mark.parametrize(
    "status, payload, failed",
    [
        (200, _row(rate=float("nan")), False),
        (200, _row(quote="GBP"), False),
        (200, _row(date="2026-12-19"), False),
        (200, _row(date="soon"), False),
        (200, ValueError("not JSON"), True),
        (200, InvalidOperation("1e99999999999999999999"), True),
        (302, _row(), False),
        (503, {}, True),
        (None, requests.Timeout("no answer"), True),
    ],
)
def test_bad_answer_of_the_bank_is_no_rate(app, monkeypatch, time_freezer, status, payload, failed):
    _use_bank()
    asked = []

    def answer(**kwargs):
        if isinstance(payload, Exception):
            raise payload
        return payload

    def get(url, **kwargs):
        asked.append(url)
        return answer() if status is None else SimpleNamespace(status_code=status, json=answer)

    monkeypatch.setattr(frankfurter.requests, "get", get)

    assert CurrencyService.find_rate("USD", "GEL", FRIDAY) is None
    # No other source is asked instead
    assert asked == ["https://api.frankfurter.dev/v2/rates"]
    # A failure is forgotten in half a minute, that there is no rate in ten; the button of a person always asks
    for at, times in (("12:00:20", 1), ("12:01:00", 2 if failed else 1)):
        time_freezer(f"2026-12-22 {at}")
        assert CurrencyService.find_rate("USD", "GEL", FRIDAY) is None
        assert len(asked) == times
    assert CurrencyService.look_up("USD", "GEL", FRIDAY)["error"] == "invalid"
    assert len(asked) == times + 1
    assert ExchangeRate.query.count() == 0


def test_entered_rate_wins_over_the_bank(app, source):
    _use_bank()
    assert CurrencyService.find_rate("USD", "GEL", FRIDAY).rate == Decimal("2.5857")
    CurrencyService.save_manual_rate("USD", "GEL", FRIDAY, "2.6000", replace=True)

    found = CurrencyService.find_rate("USD", "GEL", FRIDAY)
    assert (found.rate, found.manual) == (Decimal("2.6"), True)
    assert CurrencyService.find_rate("EUR", "USD", FRIDAY).rate == Decimal("2.7688") / Decimal("2.6")
    assert ExchangeRate.query.filter_by(base_code="USD").one().rate == Decimal("2.6")
    # Also for a pair without the currency of the bank
    CurrencyService.save_manual_rate("EUR", "USD", FRIDAY, "1.1")
    assert CurrencyService.find_rate("EUR", "USD", FRIDAY) == (Decimal("1.1"), None, True)


def test_rate_entered_while_the_bank_answers_stays(app, source, monkeypatch):
    _use_bank()
    ask_the_bank = frankfurter.requests.get

    def get(*args, **options):
        if not ExchangeRate.query.count():
            assert CurrencyService.save_manual_rate("USD", "GEL", FRIDAY, "2.6000")["success"]
            db.session.commit()
        return ask_the_bank(*args, **options)

    monkeypatch.setattr(frankfurter.requests, "get", get)

    assert CurrencyService.find_rate("USD", "GEL", FRIDAY) == (Decimal("2.6"), None, True)
    assert [(row.rate, row.source) for row in ExchangeRate.query] == [(Decimal("2.6"), "manual")]


def test_administrator_chooses_a_bank_and_fetches_a_rate(admin_authenticated_client, source):
    def choose(code):
        admin_authenticated_client.post("/admin/exchange-rates/bank", data={"bank": code})
        db.session.expire_all()
        settings = Settings.get_settings()
        return settings.exchange_rate_provider, settings.exchange_rate_pivot

    admin_authenticated_client.get("/admin/exchange-rates")
    assert source.calls == []
    assert choose("nbg") == ("NBG", "GEL")
    assert choose("XYZ") == ("NBG", "GEL")
    assert choose("../rates") == ("NBG", "GEL")
    assert len(source.calls) == 2

    form = {"base_code": "EUR", "quote_code": "USD", "date": FRIDAY.isoformat(), "fetch": "1"}
    page = admin_authenticated_client.post("/admin/exchange-rates", data=form, follow_redirects=True)
    assert "Rate of the bank of 2026-12-18: 1 EUR = 1.0708 USD" in page.get_data(as_text=True)
    assert ExchangeRate.query.count() == 2
    source.published = {}
    assert (
        admin_authenticated_client.post("/admin/exchange-rates", data={**form, "date": "2026-12-01"}).status_code == 400
    )

    assert choose("") == (None, None)
