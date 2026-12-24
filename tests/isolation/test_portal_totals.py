"""The numbers of the portal count every record of the client, not the latest ones, and never mix currencies."""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from factories import ClientFactory, ExpenseFactory, InvoiceFactory, TimeEntryFactory

from app import db
from app.models import ExtraGood, Invoice, Project
from app.services.credit_note_service import CreditNoteService

from .test_portal_sections import choose, open_pages

pytestmark = [pytest.mark.integration, pytest.mark.routes, pytest.mark.invoices]


def add_invoices(world, admin_user, count, amount, **values):
    project = db.session.get(Project, world["ALFA"].project_id)
    for number in range(count):
        invoice = InvoiceFactory.build(
            invoice_number=f"{values.get('currency_code', 'EUR')}-{amount}-{number:02d}",
            project_fk=project,
            created_by=admin_user.id,
        )
        invoice.status, invoice.total_amount = "sent", Decimal(amount)
        for name, value in values.items():
            setattr(invoice, name, value)
        db.session.add(invoice)
    db.session.commit()


def amounts(browser):
    """Amounts in the cards of the dashboard."""
    return re.findall(r">((?:[A-Z]{3} )?\d+\.\d\d)</(?:p|span)>", browser.get("/client-portal/dashboard").text)


def test_all_invoices_are_counted_and_listed(world, portal_as, admin_user):
    for invoice_id in world["ALFA"].invoice_ids.values():
        db.session.delete(db.session.get(InvoiceFactory._meta.model, invoice_id))
    add_invoices(world, admin_user, 60, 100)
    credited = Invoice.query.filter_by(invoice_number="EUR-100-00").one()
    CreditNoteService.create_amount_credit(credited, admin_user.id, Decimal(30), auto_issue=True)
    CreditNoteService.create_amount_credit(credited, admin_user.id, Decimal(7))  # not issued yet, so it does not count
    db.session.commit()
    browser = portal_as("ALFA", "native")
    assert amounts(browser) == ["5970.00"]
    assert ">60</p>" in browser.get("/client-portal/dashboard").text
    first, second = (browser.get(f"/client-portal/invoices?page={page}").text for page in (1, 2))
    numbers = [set(re.findall(r"EUR-100-\d\d", text)) for text in (first, second)]
    assert [len(found) for found in numbers] == [50, 10] and not numbers[0] & numbers[1]


def test_invoice_filters(world, portal_as, admin_user):
    late = date.today() - timedelta(days=5)
    add_invoices(world, admin_user, 1, 1)
    add_invoices(world, admin_user, 1, 2, payment_status="partially_paid", due_date=late)
    add_invoices(world, admin_user, 1, 3, payment_status="fully_paid", status="paid", due_date=late)
    add_invoices(world, admin_user, 1, 4, payment_status="overpaid", due_date=late)
    browser = portal_as("ALFA", "native")
    found = {}
    for status in ("all", "paid", "unpaid", "overdue"):
        text = browser.get(f"/client-portal/invoices?status={status}").text
        found[status] = "".join(sorted(set(re.findall(r"EUR-(\d)-00", text))))
    assert found == {"all": "1234", "paid": "34", "unpaid": "12", "overdue": "2"}


def test_all_hours_are_counted(world, portal_as, admin_user):
    project = db.session.get(Project, world["ALFA"].project_id)  # it has an entry of 2 hours already
    for number in range(120):
        start = datetime(2025, 1, 1, 9) + timedelta(days=number)
        entry = TimeEntryFactory.build(
            user_fk=None, project_fk=None, user_id=admin_user.id, project_id=project.id, start_time=start
        )
        entry.end_time, entry.duration_seconds = start + timedelta(hours=1), 3600
        db.session.add(entry)
    db.session.commit()
    browser = portal_as("ALFA", "native")
    assert ">122.0</p>" in browser.get("/client-portal/dashboard").text
    assert "122.00h" in browser.get("/client-portal/projects").text
    assert "Total Hours,122.0" in browser.get("/client-portal/reports?format=csv").text
    text = browser.get("/client-portal/time-entries?page=3").text
    assert "122.00h" in text and text.count("1.00h") == 21
    # The oldest days are found by the filter too; "to" includes its day, and a wrong date is ignored
    january = browser.get("/client-portal/time-entries?date_from=2025-01-01&date_to=2025-01-31").text
    assert "31.00h" in january
    assert "122.00h" in browser.get("/client-portal/time-entries?date_from=x&date_to=9999-12-31").text


@pytest.mark.parametrize("detail", [None, "summary", "detailed"])
def test_new_client_opens_every_page(world, alfa, app, detail):
    client = ClientFactory(name="New client")
    client.portal_enabled, client.portal_username = True, "new-portal"
    client.set_portal_password("password123")
    choose(client, time_detail=detail)
    browser = app.test_client()
    browser.post("/client-portal/login", data={"username": "new-portal", "password": "password123"})
    for url in open_pages(closed=["prepayment"]):  # nothing is paid in advance yet
        assert browser.get(url, follow_redirects=True).status_code == 200, url
    assert amounts(browser) == ["0.00"]
    welcome = "Projects, invoices, and time entries will appear here"
    assert welcome in browser.get("/client-portal/dashboard").text
    choose(client, show_projects=False)
    assert welcome not in browser.get("/client-portal/dashboard").text  # it promises only what is open


def test_lines_of_an_invoice_add_up_to_its_subtotal(world, portal_as, admin_user):
    invoice = db.session.get(Invoice, world["ALFA"].invoice_ids["sent"])
    project = db.session.get(Project, world["ALFA"].project_id)
    db.session.add(ExtraGood("Licence", Decimal(15), quantity=2, created_by=admin_user.id, invoice_id=invoice.id))
    expense = ExpenseFactory(
        user_fk=admin_user, project_fk=project, title="Servers", amount=Decimal(110), vendor="Our vendor"
    )
    expense.mark_as_invoiced(invoice.id)
    db.session.flush()
    invoice.calculate_totals()
    db.session.commit()
    text = portal_as("ALFA", "native").get(f"/client-portal/invoices/{invoice.id}").text
    lines = re.findall(r'data-label="Total">(\d+\.\d\d) ', text)
    assert lines[-2:] == ["30.00", "110.00"]
    assert sum(map(Decimal, lines)) == invoice.subtotal
    assert "Servers" in text and "Licence" in text and "Our vendor" not in text
