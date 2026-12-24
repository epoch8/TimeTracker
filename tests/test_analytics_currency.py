"""Payment analytics keep each currency separate.

Payments of USD 1000 and GEL 2585.70 added together give 3585.70, which is not an amount in any currency.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from factories import InvoiceFactory, PaymentFactory, TimeEntryFactory

from app import db
from app.models import Settings

pytestmark = [pytest.mark.integration, pytest.mark.routes]

ENDPOINTS = (
    "summary-with-comparison",
    "payments-over-time",
    "payments-by-status",
    "payments-by-method",
    "payment-summary",
    "revenue-vs-payments",
)
TODAY = date.today()


@pytest.fixture(autouse=True)
def usd_by_default(app):
    Settings.get_settings().currency = "USD"
    db.session.commit()


@pytest.fixture
def add_payment(user, project):
    def add(amount, currency, status="completed", method="cash", day=TODAY, own_code=True):
        invoice = InvoiceFactory(
            project_id=project.id, client_id=project.client_id, created_by=user.id, currency_code=currency
        )
        PaymentFactory(
            invoice_id=invoice.id,
            amount=Decimal(amount),
            currency=currency if own_code else None,
            status=status,
            method=method,
            payment_date=day,
            received_by=None,
        )
        db.session.commit()

    return add


@pytest.fixture
def two_currencies(add_payment):
    add_payment("1000.00", "USD")
    add_payment("2585.70", "GEL", method="bank_transfer", own_code=False)


@pytest.fixture
def get(admin_authenticated_client):
    def fetch(endpoint):
        response = admin_authenticated_client.get(f"/api/analytics/{endpoint}?days=30")
        assert response.status_code == 200
        return response.get_json()

    return fetch


def test_chart_draws_one_currency_and_lists_the_others(get, two_currencies, add_payment):
    add_payment("30.00", "USD", status="pending", method="bank_transfer")
    data = get("payments-by-status")
    assert (data["labels"], data["currency"]) == (["Completed", "Pending"], "USD")
    assert data["count_dataset"]["data"] == [2, 1]
    assert data["amount_dataset"]["data"] == [1000, 30]
    assert data["by_currency"] == {"USD": {"completed": 1000, "pending": 30}, "GEL": {"completed": 2585.7}}

    data = get("payments-by-method")
    assert (data["labels"], data["datasets"][0]["data"]) == (["Cash", "Bank Transfer"], [1000, 30])
    assert data["by_currency"] == {"USD": {"cash": 1000, "bank_transfer": 30}, "GEL": {"bank_transfer": 2585.7}}

    data = get("payments-over-time")
    assert (data["labels"][-1], data["datasets"][0]["data"][-1]) == (TODAY.isoformat(), 1000)
    assert data["by_currency"]["GEL"] == {TODAY.isoformat(): 2585.7}


def test_payment_summary_does_not_compare_different_currencies(get, add_payment):
    add_payment("1000.00", "USD")
    add_payment("2585.70", "GEL", day=TODAY - timedelta(days=40))
    data = get("payment-summary")
    assert (data["total_amount"], data["amount_change"], data["count_change"]) == (1000, None, 0)


def test_one_currency_answers_as_before(get, add_payment):
    add_payment("1000.00", "USD")
    add_payment("500.00", "USD", status="pending")
    add_payment("1000.00", "USD", day=TODAY - timedelta(days=40))
    data = get("payment-summary")
    assert (data["total_amount"], data["amount_change"], data["avg_payment"]) == (1500, 50, 750)
    assert (data["completed_amount"], data["pending_amount"]) == (1000, 500)
    data = get("revenue-vs-payments")
    assert (data["actual_payments"], data["outstanding"], data["data"]) == (1000, -1000, [1000, 0])
    assert get("summary-with-comparison")["total_payments"] == 1000
    # Only money received
    assert sum(get("payments-over-time")["datasets"][0]["data"]) == 1000


@pytest.mark.parametrize("currencies", [("USD", "GEL"), ("GEL",)])
def test_revenue_is_not_compared_with_payments_in_another_currency(get, add_payment, currencies):
    for currency in currencies:
        add_payment("100.00", currency)
    data = get("revenue-vs-payments")
    assert data["currency"] == "USD"
    assert (data["actual_payments"], data["outstanding"], data["collection_rate"]) == (None, None, None)
    assert data["by_currency"] == {currency: {"actual_payments": 100} for currency in currencies}


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_user_sees_payments_of_own_projects_only(authenticated_client, user, project, two_currencies, endpoint):
    url = f"/api/analytics/{endpoint}?days=30"
    hidden = authenticated_client.get(url).get_json()
    assert "2585.7" not in str(hidden) and "GEL" not in str(hidden)

    TimeEntryFactory(user_fk=user, project_fk=project)
    db.session.commit()
    data = authenticated_client.get(url).get_json()
    assert set(data["by_currency"]) == {"USD", "GEL"}
    assert "3585.7" not in str(data)


def test_payment_counts_once_for_a_user_with_several_time_entries(authenticated_client, user, project, add_payment):
    for _ in range(2):
        TimeEntryFactory(user_fk=user, project_fk=project)
    add_payment("1000.00", "USD")
    data = authenticated_client.get("/api/analytics/summary-with-comparison?days=30").get_json()
    assert (data["total_payments"], data["payment_count"]) == (1000, 1)
