"""A client sees an invoice, and what is said about it, from its issue to its cancellation."""

import csv
import io
import re

import pytest
from flask import url_for

from app import db
from app.models import ClientNotification, Invoice
from app.services import InvoiceService

from .markers import marker
from .portal_routes import API_PREFIX

pytestmark = [pytest.mark.integration, pytest.mark.routes, pytest.mark.invoices]

ISSUED = {"issued", "sent", "overdue", "paid"}
BOTH_LOGINS = pytest.mark.parametrize("mode", ["native", "user"])


def _statuses(response):
    """Statuses of the invoices of ALFA that a page names."""
    return {status for status in ISSUED | {"draft", "cancelled"} if marker("ALFA", status) in response.text}


@BOTH_LOGINS
def test_client_sees_only_issued_invoices(world, portal_as, api_as, plain_pdf, mode):
    browser, api = portal_as("ALFA", mode), api_as("ALFA")
    assert _statuses(browser.get("/client-portal/invoices")) == ISSUED
    assert _statuses(browser.get("/client-portal/dashboard")) == ISSUED
    assert _statuses(api.get(f"{API_PREFIX}/invoices")) == ISSUED

    pages = ("view_invoice", "invoice_pdf", "pay_invoice", "checkout_invoice", "payment_success")
    for status, invoice_id in world["ALFA"].invoice_ids.items():
        urls = [url_for(f"client_portal.{page}", _external=False, invoice_id=invoice_id) for page in pages]
        answers = [browser.get(url).status_code for url in urls]
        answers.append(api.get(f"{API_PREFIX}/invoices/{invoice_id}").status_code)
        # Online payment is not set up: its pages send the client back to the invoice
        assert answers == ([200, 200, 302, 302, 302, 200] if status in ISSUED else [404] * 6), status


def test_totals_count_only_issued_invoices(world, portal_as):
    amounts = {"sent": 4200, "draft": 1000, "cancelled": 500}
    for status, invoice_id in world["ALFA"].invoice_ids.items():
        db.session.get(Invoice, invoice_id).total_amount = amounts.get(status, 0)
    db.session.commit()
    browser = portal_as("ALFA", "native")
    assert re.findall(r">(\d+\.\d\d)</p>", browser.get("/client-portal/dashboard").text) == ["4200.00"]
    report = browser.get("/client-portal/reports?format=csv").text
    rows = {row[0]: row[1] for row in csv.reader(io.StringIO(report)) if len(row) == 2}
    assert float(rows["Total Invoiced"]) == float(rows["Outstanding"]) == 4200


def test_notifications_follow_the_invoice(world, portal_as):
    alfa = world["ALFA"]
    for status, invoice_id in alfa.invoice_ids.items():
        notice = ClientNotification(client_id=alfa.client_id, type="invoice_created", title=marker("ALFA", status))
        notice.message, notice.extra_data = "A new invoice has been created.", {"invoice_id": invoice_id}
        db.session.add(notice)
    db.session.commit()
    browser = portal_as("ALFA", "native")
    page = browser.get("/client-portal/notifications")
    assert _statuses(page) == ISSUED
    assert marker("ALFA", "notification") in page.text  # not about an invoice
    assert "5 Unread" in browser.get("/client-portal/dashboard").text

    assert InvoiceService().transition_status(db.session.get(Invoice, alfa.invoice_ids["sent"]), "cancelled")["success"]
    db.session.commit()
    assert _statuses(browser.get("/client-portal/notifications")) == ISSUED - {"sent"}
    assert "4 Unread" in browser.get("/client-portal/dashboard").text
