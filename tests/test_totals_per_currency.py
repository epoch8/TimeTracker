"""Payment totals keep each currency separate, and cancelled invoices are not added up."""

import re
from decimal import Decimal
from io import BytesIO

import pytest
from factories import InvoiceFactory, PaymentFactory
from openpyxl import load_workbook

from app import db
from app.models import Settings
from app.services import InvoiceService

pytestmark = [pytest.mark.integration, pytest.mark.invoices]


@pytest.fixture(autouse=True)
def usd_by_default(app):
    Settings.get_settings().currency = "USD"
    db.session.commit()


@pytest.fixture
def add_invoice(user, project):
    def add(total, currency, status="sent", paid="0"):
        invoice = InvoiceFactory(
            project_id=project.id, client_id=project.client_id, created_by=user.id, currency_code=currency
        )
        invoice.subtotal = invoice.total_amount = Decimal(total)
        invoice.amount_paid = Decimal(paid)
        invoice.status = status
        invoice.update_payment_status()
        db.session.commit()
        return invoice

    return add


def add_payment(invoice, amount, currency=None, fee="0", **values):
    net = Decimal(amount) - Decimal(fee)
    values = {"method": "cash", "gateway_fee": Decimal(fee), "net_amount": net, **values}
    PaymentFactory(invoice_id=invoice.id, amount=Decimal(amount), currency=currency, received_by=None, **values)
    db.session.commit()


@pytest.fixture
def two_currencies(add_invoice):
    """Two open invoices, with a payment that was not received"""
    eur, usd = add_invoice("1000.00", "EUR", paid="50.00"), add_invoice("1000.00", "USD", paid="100.00")
    add_payment(eur, "50.00", "EUR", method="paypal")
    add_payment(eur, "20.00", "EUR", status="failed")
    add_payment(usd, "100.00", fee="3.00")  # saved without a currency: the one of the invoice


def _page(client, url):
    response = client.get(url)
    assert response.status_code == 200
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", response.get_data(as_text=True)))


def test_cancelled_invoice_is_not_in_the_totals(authenticated_client, user, add_invoice):
    """An invoice cancelled and issued again is one invoice, above the list and in its Excel export"""
    add_invoice("1000.00", "USD", status="cancelled")
    add_invoice("1000.00", "USD", paid="400.00")
    summary = InvoiceService().list_invoices(user_id=user.id, is_admin=False)["summary"]
    assert (summary["total_amount"], summary["paid_amount"], summary["outstanding_amount"]) == (1000, 400, 600)
    response = authenticated_client.get("/invoices/export/excel")
    rows = {row[0]: row[1] for row in load_workbook(BytesIO(response.data)).active.iter_rows(values_only=True)}
    assert (rows["Total Invoiced:"], rows["Total Paid:"], rows["Total Outstanding:"]) == (1000, 400, 600)


def test_reports_page_shows_each_currency(admin_authenticated_client, two_currencies):
    page = _page(admin_authenticated_client, "/reports")
    assert "EUR 50.00 USD 100.00 Total Payments" in page and "EUR 50.00 USD 97.00 Net Received" in page


def test_payment_statistics_per_currency(authenticated_client, two_currencies):
    stats = authenticated_client.get("/api/payments/stats").get_json()
    assert (stats["total_payments"], stats["total_amount"], stats["total_net"]) == (3, None, None)
    assert stats["by_currency"]["USD"] == {"total_amount": 100, "total_fees": 3, "total_net": 97}
    assert stats["by_status"]["completed"] == {
        "count": 2,
        "amount": None,
        "by_currency": {"EUR": {"amount": 50}, "USD": {"amount": 100}},
    }
    assert stats["by_method"]["paypal"] == {"count": 1, "amount": 50, "by_currency": {"EUR": {"amount": 50}}}
