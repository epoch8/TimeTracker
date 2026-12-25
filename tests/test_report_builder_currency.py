"""Custom reports and scheduled emails keep each currency separate.

USD 1000, EUR 1000 and GEL 2585.70 added together give 4585.70, which is not an amount in any currency.
"""

import json
import re
from decimal import Decimal

import pytest
from factories import ExpenseFactory, InvoiceFactory

from app import db
from app.models import SavedReportView, Settings
from app.models.reporting import ReportEmailSchedule
from app.routes.custom_reports import generate_report_data
from app.services.scheduled_report_service import ScheduledReportService

pytestmark = [pytest.mark.integration]

THREE = [("1000.00", "USD"), ("1000.00", "EUR"), ("2585.70", "GEL")]


@pytest.fixture(autouse=True)
def usd_by_default(app):
    Settings.get_settings().currency = "USD"
    db.session.commit()


@pytest.fixture
def add_invoices(user, project):
    def add(rows, status="sent"):
        for total, currency in rows:
            invoice = InvoiceFactory(
                project_id=project.id, client_id=project.client_id, created_by=user.id, currency_code=currency
            )
            invoice.total_amount = Decimal(total)
            invoice.status = status
        db.session.commit()

    return add


@pytest.fixture
def invoice_view(user):
    config = {"data_source": "invoices", "filters": {}, "components": ["summary", "table"]}
    view = SavedReportView(name="Invoices", owner_id=user.id, scope="private", config_json=json.dumps(config))
    db.session.add(view)
    db.session.commit()
    return view


def _text(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


@pytest.mark.parametrize(
    "rows, total, by_currency",
    [
        (THREE, None, {"EUR": 1000, "GEL": 2585.7, "USD": 1000}),
        ([("1000.00", "USD"), ("20.50", "USD")], 1020.5, {"USD": 1020.5}),
    ],
)
@pytest.mark.parametrize("source", ["invoices", "expenses"])
def test_report_builder_totals_per_currency(user, project, add_invoices, source, rows, total, by_currency):
    if source == "invoices":
        add_invoices(rows)
        add_invoices([("300.00", "CHF")], status="cancelled")  # listed, but not counted
    for amount, currency in rows:
        ExpenseFactory(user_fk=user, project_fk=project, amount=Decimal(amount), currency_code=currency)
    db.session.commit()
    summary = generate_report_data({"data_source": source, "filters": {}}, user.id)["summary"]
    assert summary["total_amount"] == total
    assert {code: row["total_amount"] for code, row in summary["by_currency"].items()} == by_currency


def test_report_page_shows_each_currency(authenticated_client, add_invoices, invoice_view):
    add_invoices(THREE)
    response = authenticated_client.get(f"/reports/builder/{invoice_view.id}")
    page = _text(response.get_data(as_text=True))
    assert "Total Amount EUR 1000.00 GEL 2585.70 USD 1000.00" in page
    assert "4585.7" not in page and "None" not in page


@pytest.mark.parametrize(
    "rows, expected",
    [(THREE, "Total Amount: EUR 1000.00, GEL 2585.70, USD 1000.00"), (THREE[:1], "Total Amount: 1000.00")],
)
def test_scheduled_email_shows_each_currency(user, add_invoices, invoice_view, monkeypatch, rows, expected):
    add_invoices(rows)
    schedule = ReportEmailSchedule(
        saved_view_id=invoice_view.id, recipients="owner@example.com", cadence="weekly", created_by=user.id
    )
    db.session.add(schedule)
    db.session.commit()
    sent = []
    monkeypatch.setattr("app.services.scheduled_report_service.send_email", lambda **mail: sent.append(mail))

    assert ScheduledReportService().generate_and_send_report(schedule.id)["success"]

    email = _text(sent[0]["html_body"])
    assert expected in email
    assert "4585.7" not in email
