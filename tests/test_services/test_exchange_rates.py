"""Exchange rates by date: entering, correcting and using them. Without a rate nothing is converted."""

from datetime import date
from decimal import Decimal

import pytest

from app import db
from app.models import ApiToken, AuditLog, Client, Currency, ExchangeRate
from app.services.currency_service import CurrencyService, RateNotFound

pytestmark = [pytest.mark.integration, pytest.mark.invoices]

FRIDAY = date(2026, 12, 18)
PAGE = "/admin/exchange-rates"


@pytest.fixture(autouse=True)
def tuesday(time_freezer):
    """Today is Tuesday, 22 December 2026."""
    time_freezer("2026-12-22 12:00:00")


def _save(rate="2.5857", base="USD", quote="GEL", day=FRIDAY, **kwargs):
    return CurrencyService.save_manual_rate(base, quote, day, rate, **kwargs)


def _saved_rates():
    db.session.expire_all()
    return [(r.base_code, r.quote_code, r.rate) for r in ExchangeRate.query.order_by(ExchangeRate.id)]


@pytest.mark.parametrize(
    "amount, source, target, expected",
    [("100", "USD", "GEL", "258.57"), ("2585.70", "GEL", "USD", "1000.00"), ("270", "GEL", "USD", "104.42")],
)
def test_entered_rate_converts_both_ways(app, amount, source, target, expected):
    assert Currency.query.count() == 0
    assert _save()["success"]

    assert CurrencyService.convert(Decimal(amount), source, target, FRIDAY) == Decimal(expected)


def test_nothing_is_converted_without_a_rate(app):
    assert CurrencyService.find_rate("USD", "GEL", FRIDAY) is None
    with pytest.raises(RateNotFound):
        CurrencyService.convert(Decimal("100"), "USD", "GEL", FRIDAY)
    assert CurrencyService.find_rate("USD", "USD", FRIDAY).rate == 1


@pytest.mark.parametrize(
    "field, values",
    [("rate", {"rate": bad}) for bad in ("0", "NaN", "abc", "0.000000001", "10000000000")]
    + [
        ("date", {"day": date(2026, 12, 23)}),
        ("date", {"day": date(20, 12, 18)}),
        ("quote_code", {"quote": "USD"}),
        ("quote_code", {"quote": "UDS"}),
    ],
)
def test_wrong_rate_is_refused(app, field, values):
    result = _save(**values)

    assert (result["success"], result["field"]) == (False, field)
    assert ExchangeRate.query.count() == 0


@pytest.mark.parametrize(
    "values, error, confirm, saved",
    [
        # The same day again, in either direction, corrects the first rate
        ({"rate": "2.6000"}, "exists", {"replace": True}, [("USD", "GEL", Decimal("2.6"))]),
        (
            {"base": "GEL", "quote": "USD", "rate": "0.4"},
            "exists",
            {"replace": True, "confirmed": True},
            [("GEL", "USD", Decimal("0.4"))],
        ),
        # A slip in the decimal point
        (
            {"rate": "25.857", "day": date(2026, 12, 21)},
            "unusual",
            {"confirmed": True},
            [("USD", "GEL", Decimal("2.5857")), ("USD", "GEL", Decimal("25.857"))],
        ),
    ],
)
def test_second_or_unusual_rate_asks_first(app, values, error, confirm, saved):
    _save()

    assert _save(**values)["error"] == error
    assert _saved_rates() == [("USD", "GEL", Decimal("2.5857"))]
    assert _save(**values, **confirm)["success"]
    assert _saved_rates() == saved


def test_rate_saved_at_the_same_moment_keeps_the_work_of_the_caller(app, test_client, monkeypatch):
    _save()
    test_client.name = "Renamed"
    # The other rate was saved after this request had looked for one
    monkeypatch.setattr(CurrencyService, "_rates_of_day", staticmethod(lambda *args, **options: []))

    assert _save("2.6000")["error"] == "exists"

    db.session.commit()
    assert _saved_rates() == [("USD", "GEL", Decimal("2.5857"))]
    assert Client.query.filter_by(name="Renamed").count() == 1


@pytest.mark.security
@pytest.mark.parametrize("who, status", [("user", 403), ("portal", 302)])
def test_only_administrators_open_the_page(app, user, test_client, authenticated_client, who, status):
    if who == "portal":
        user.client_id, user.client_portal_enabled, user.portal_only = test_client.id, True, True
        db.session.commit()
    form = {"base_code": "USD", "quote_code": "GEL", "date": FRIDAY.isoformat(), "rate": "2.5857"}

    assert authenticated_client.get(PAGE).status_code == status
    assert authenticated_client.post(PAGE, data=form).status_code == status
    assert authenticated_client.post(f"{PAGE}/bank", data={"bank": "ECB"}).status_code == status
    assert ExchangeRate.query.count() == 0


def test_administrator_corrects_a_rate_on_the_page(admin_authenticated_client):
    client = admin_authenticated_client
    form = {"base_code": "usd", "quote_code": "GEL", "date": FRIDAY.isoformat(), "rate": "2.5857"}
    page = client.post(PAGE, data=form, follow_redirects=True).get_data(as_text=True)
    assert "1 USD = 2.5857 GEL" in page and "1 GEL = 0.38674 USD" in page

    form["rate"] = "2.6"
    answer = client.post(PAGE, data=form)
    assert answer.status_code == 409 and "Save anyway" in answer.get_data(as_text=True)
    # The answer to that question does not cover another number typed after it
    asked = f"USD/GEL/{FRIDAY.isoformat()}/2.6"
    assert client.post(PAGE, data={**form, "rate": "26", "confirm": asked}).status_code == 409
    assert _saved_rates() == [("USD", "GEL", Decimal("2.5857"))]

    assert client.post(PAGE, data={**form, "confirm": asked}).status_code == 302
    assert _saved_rates() == [("USD", "GEL", Decimal("2.6"))]
    logged = AuditLog.query.filter_by(entity_type="ExchangeRate", field_name="rate").one()
    assert "2.6" in logged.new_value and logged.user_id

    # A slip in the decimal point is asked about too
    answer = client.post(PAGE, data={**form, "date": "2026-12-19", "rate": "25.857"})
    assert answer.status_code == 409 and "Save anyway" in answer.get_data(as_text=True)
    assert ExchangeRate.query.count() == 1


def test_api_checks_rates_and_marks_a_corrected_one(client_with_token):
    url = "/api/v1/exchange-rates"
    ApiToken.query.one().scopes = "admin:all"
    db.session.add_all([Currency(code="EUR", name="Euro"), Currency(code="GEL", name="Lari")])
    db.session.flush()
    bank_rate = ExchangeRate(base_code="EUR", quote_code="GEL", date=FRIDAY, rate=Decimal("2.7688"), source="ECB")
    bank_rate.published_on = FRIDAY
    db.session.add(bank_rate)
    db.session.commit()
    body = {"base_code": "USD", "quote_code": "GEL", "rate": 2.5857, "date": FRIDAY.isoformat()}

    assert client_with_token.post(url, json=body).status_code == 201
    assert client_with_token.post(url, json=body).status_code == 409
    for wrong in ({"rate": "NaN"}, {"date": "18.12.2026"}):
        answer = client_with_token.post(url, json={**body, **wrong})
        assert (answer.status_code, answer.get_json()["error_code"]) == (400, "validation_error"), wrong
    for wrong in ({}, {"rate": "-1"}):
        assert client_with_token.patch(f"{url}/{bank_rate.id}", json=wrong).status_code == 400
    assert not db.session.get(ExchangeRate, bank_rate.id).is_manual
    assert client_with_token.patch(f"{url}/{bank_rate.id}", json={"rate": "2.8"}).status_code == 200

    listed = client_with_token.get(f"{url}?base_code=EUR").get_json()["exchange_rates"]
    assert [(r["rate"], r["source"], r["published_on"]) for r in listed] == [(2.8, "manual", None)]
