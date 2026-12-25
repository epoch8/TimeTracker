"""Prepaid money is received once, when it comes in: a payment from a prepayment is not received again.

A client paid 12,000 in advance. One invoice, 3,000, is paid from it; another one, 500, the client paid itself.
"""

import io
import re
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from factories import ClientFactory, InvoiceFactory, PaymentFactory, PrepaymentFactory, ProjectFactory
from openpyxl import load_workbook

from app import db
from app.integrations.quickbooks import QuickBooksConnector
from app.models import Permission, Role
from app.models.prepayment import REFUND, PrepaymentReceipt
from app.services import ReportingService
from app.services.currency_service import CurrencyService
from app.services.metrics_service import MetricsService

pytestmark = [pytest.mark.integration]


@pytest.fixture
def paid(app, admin_user):
    """The two payments, one of them from the prepayment, and an earlier one that was given back to it"""
    client = ClientFactory(currency_code="USD")
    project = ProjectFactory(client_id=client.id)
    prepayment = PrepaymentFactory(client=client)

    def pay(amount, **values):
        invoice = InvoiceFactory(
            client_id=client.id, project_id=project.id, created_by=admin_user.id, currency_code="USD"
        )
        invoice.total_amount, invoice.status = Decimal(amount), "paid"
        return PaymentFactory(
            invoice_id=invoice.id, amount=Decimal(amount), currency="USD", received_by=admin_user.id, **values
        )

    draw = pay("3000", prepayment_id=prepayment.id, method="prepayment")
    pay("700", prepayment_id=prepayment.id, method="prepayment", status="refunded")
    own = pay("500")
    # The 30 days before: nothing but a payment from the prepayment
    earlier = pay("40", prepayment_id=prepayment.id, payment_date=CurrencyService.today() - timedelta(days=45))
    db.session.commit()
    return SimpleNamespace(client=client, project=project, prepayment=prepayment, draw=draw, own=own, earlier=earlier)


ANALYTICS = "/api/analytics/{}?days=30"


@pytest.mark.parametrize(
    "page, received",
    [
        (ANALYTICS.format("summary-with-comparison"), lambda data: (data["total_payments"], data["payment_count"])),
        (ANALYTICS.format("payments-over-time"), lambda data: (sum(data["datasets"][0]["data"]), 1)),
        (
            ANALYTICS.format("payments-by-status"),
            lambda data: (sum(data["amount_dataset"]["data"]), sum(data["count_dataset"]["data"])),
        ),
        (ANALYTICS.format("payments-by-method"), lambda data: (sum(data["datasets"][0]["data"]), len(data["labels"]))),
        (ANALYTICS.format("payment-summary"), lambda data: (data["total_amount"], data["payment_count"])),
        (ANALYTICS.format("payment-summary"), lambda data: (data["completed_amount"], 1 + data["count_change"])),
        (ANALYTICS.format("revenue-vs-payments"), lambda data: (data["by_currency"]["USD"]["actual_payments"], 1)),
        ("/api/payments/stats", lambda data: (data["total_amount"], data["total_payments"])),
        (None, lambda data: (data["by_currency"]["USD"]["total_payments"], data["payment_count"])),
    ],
    ids=["summary", "by day", "by status", "by method", "period", "completed", "revenue", "stats", "reports page"],
)
def test_received_money_is_counted_once(paid, admin_user, admin_authenticated_client, page, received):
    if page:
        data = admin_authenticated_client.get(page).get_json()
    else:
        data = ReportingService().get_reports_summary(admin_user.id, is_admin=True)["summary"]
    assert received(data) == (500, 1)


def test_payments_list_and_export_keep_the_rows_but_not_the_sum(paid, admin_authenticated_client):
    html = admin_authenticated_client.get("/payments").get_data(as_text=True)
    assert (html.count(">From prepayment<"), html.count(">Returned to prepayment<")) == (3, 1)
    assert ">Refunded</span>" not in html  # nothing went back to the client
    assert "500.00</p>" in html and "3500.00" not in html and "3540.00" not in html
    assert "3 from prepayments not counted" in html

    export = admin_authenticated_client.get("/payments/export/excel").data
    rows = list(load_workbook(io.BytesIO(export)).active.iter_rows(values_only=True))
    marks = {row[0]: row[rows[0].index("From Prepayment")] for row in rows[1:5]}
    assert (marks[paid.draw.id], marks[paid.own.id]) == ("Yes", None)
    totals = {row[0]: row[1] for row in rows[5:] if row[0]}
    assert (totals["Total Amount:"], totals["Total Net Amount:"], totals["Total Payments:"]) == (500, 500, 1)
    assert totals["Paid From Prepayments:"] == 3040


def test_profit_of_a_project_counts_what_was_paid_from_a_prepayment(paid):
    """Without it a prepaid project would have no revenue. What was given back is not revenue"""
    today = CurrencyService.today()
    rows = MetricsService().profitability_by_project(today - timedelta(days=30), today)
    assert [(row["project_id"], row["revenue"]) for row in rows] == [(paid.project.id, 3500.0)]


@pytest.mark.parametrize(
    "total, drawn, status, sent",
    [
        ("6000", "4800", "completed", 1200.0),
        ("3000", "3000", "completed", None),
        ("3000", "3000", "refunded", 3000.0),
    ],
    ids=["partly", "covered", "given back"],
)
def test_quickbooks_gets_only_what_the_client_paid_for_the_invoice(app, monkeypatch, total, drawn, status, sent):
    client = ClientFactory(currency_code="USD")
    invoice = InvoiceFactory(client_id=client.id, project_id=ProjectFactory(client_id=client.id).id)
    invoice.total_amount, invoice.status = Decimal(total), "paid"
    invoice.amount_paid = Decimal(total)
    prepayment = PrepaymentFactory(client=client)
    PaymentFactory(invoice_id=invoice.id, amount=Decimal(drawn), prepayment_id=prepayment.id, status=status)
    db.session.commit()
    connector = QuickBooksConnector.__new__(QuickBooksConnector)
    connector.integration = SimpleNamespace(config={"customer_mappings": {str(client.id): "7"}})
    monkeypatch.setattr("app.integrations.quickbooks.get_integration_ref", lambda row, _name, key: key == "invoice_id")
    posted = []
    monkeypatch.setattr(connector, "_api_request", lambda *args, json_data: posted.append(json_data["TotalAmt"]))
    connector._sync_payment(invoice, "token", "realm")
    assert posted == ([sent] if sent else [])


ALL_PROJECTS = ("view_all_clients", "view_all_projects")


def _page(request, url, user, permissions):
    """The page as the administrator sees it, or as a user with only these permissions does"""
    if permissions:
        role = Role(name="cashier")
        db.session.add(role)
        role.permissions = Permission.query.filter(Permission.name.in_(permissions)).all()
        user.roles.append(role)
    db.session.commit()
    browser = request.getfixturevalue("authenticated_client" if permissions else "admin_authenticated_client")
    return browser.get(url).get_data(as_text=True)


@pytest.mark.parametrize(
    "permissions, shown",
    [(None, True), (("manage_payments", *ALL_PROJECTS), True), (("manage_payments",), False), (ALL_PROJECTS, False)],
    ids=["admin", "all projects", "own projects only", "without the permission"],
)
def test_prepayments_received_are_a_line_of_their_own(paid, request, user, permissions, shown):
    """Receipts of the last 30 days less money returned, each currency on its own"""
    today = CurrencyService.today()
    db.session.add(PrepaymentReceipt(prepayment_id=paid.prepayment.id, kind=REFUND, received_on=today, amount=1800))
    old = PrepaymentFactory(amount="99")
    old.receipts[0].received_on = today - timedelta(days=45)
    PrepaymentFactory(currency_code="EUR", amount="1000")
    html = _page(request, "/reports", user, permissions)
    assert ("Prepayments received" in html) is shown
    assert ("10,200.00 USD" in html and "1,000.00 EUR" in html) is shown


@pytest.mark.parametrize("permissions", [None, ("manage_payments", *ALL_PROJECTS)], ids=["admin", "own invoices only"])
def test_client_page_tells_where_the_money_went(paid, request, user, permissions):
    """Received, returned and paid add up to what is left; an invoice is named to those who may open it"""
    today = CurrencyService.today()
    db.session.add(PrepaymentReceipt(prepayment_id=paid.prepayment.id, kind=REFUND, received_on=today, amount=1800))
    paid.earlier.invoice.created_by = user.id
    html = _page(request, f"/clients/{paid.client.id}", user, permissions)
    card = html[html.index('aria-labelledby="prepaymentsTitle"') :].split("</section>")[0]
    text = " ".join(re.sub(r"<[^>]+>", " ", card).split())
    for line in (
        "Received 12,000.00 USD",
        "Returned to the client −1,800.00 USD",
        "Paid for invoices −3,040.00 USD",
        "Left for the client 7,160.00 USD",
        f"Invoice {paid.earlier.invoice.invoice_number} −40.00",
    ):
        assert line in text
    foreign = paid.draw.invoice
    named = permissions is None
    assert (f"Invoice {foreign.invoice_number} −3,000.00" if named else "Invoice −3,000.00") in text
    assert (f'href="/invoices/{foreign.id}"' in card, foreign.invoice_number in card) == (named, named)
    assert "700.00" not in text  # given back to the prepayment
