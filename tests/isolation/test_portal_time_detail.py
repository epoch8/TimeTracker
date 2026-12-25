"""How much of the hours a client sees: all tracked time, or only what its issued invoices bill."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from factories import InvoiceFactory, InvoiceItemFactory, TimeEntryFactory, UserFactory

from app import db
from app.models import Activity, Invoice, InvoiceTimeLink, Project, Settings
from app.services import InvoiceService
from app.services.invoice_time_service import InvoiceTimeService

from .markers import marker
from .portal_routes import API_PREFIX
from .test_portal_sections import choose

pytestmark = [pytest.mark.integration, pytest.mark.routes, pytest.mark.security]

START = datetime(2026, 11, 3, 9)
PAGES = ("dashboard", "projects", "time-entries", "reports", "reports?format=csv", "activity")
INTERNAL = ("61.50", "9876.00", "123.0")  # rate, budget and estimate of the project


@pytest.fixture
def billed(world, alfa, admin_user) -> Invoice:
    """A draft of 80 hours: 50 of Anna, 30 of Boris. Anna's 5 hours after it, and the 2 of the world, are not billed."""
    project = db.session.get(Project, world["ALFA"].project_id)
    project.hourly_rate, project.budget_amount, project.estimated_hours = Decimal("61.50"), Decimal("9876"), 123
    entries = []
    for name, days in (("Anna", 6), ("Boris", 3)):
        person = UserFactory(username=name.lower(), full_name=f"{name} Example")
        for day in range(days):
            start = START + timedelta(days=day)
            hours = 5 if day == 5 else 10
            entry = TimeEntryFactory.build(
                user_fk=None, project_fk=None, user_id=person.id, project_id=project.id, start_time=start
            )
            entry.end_time, entry.duration_seconds = start + timedelta(hours=hours), hours * 3600
            entry.notes = f"{name} note {'unbilled' if day == 5 else day}"
            db.session.add(entry)
            entries.append(entry)
    invoice = InvoiceFactory(project_fk=project, created_by=admin_user.id, invoice_number="INV-HOURS")
    item = InvoiceItemFactory(invoice_id=invoice.id, quantity=80, unit_price=Decimal("52.50"))
    InvoiceTimeService().link_entries(invoice, item, [entry for entry in entries if "unbilled" not in entry.notes])
    db.session.commit()
    return invoice


def set_status(invoice, status):
    assert InvoiceService().transition_status(invoice, status)["success"]
    db.session.commit()


def pages(browser):
    """Text of every page that could show hours."""
    texts = {}
    for page in PAGES:
        response = browser.get(f"/client-portal/{page}")
        assert response.status_code == 200, page
        texts[page] = response.text
    return texts


def test_without_a_choice_all_time_is_shown_as_before(billed, portal_as):
    Settings.get_settings().currency = "USD"
    db.session.commit()
    texts = pages(portal_as("ALFA", "native"))
    # 87 hours, none of them issued yet, with names, but never with the internal notes
    assert "87.00h" in texts["time-entries"] and "87.0<" in texts["dashboard"] and "87.0" in texts["reports?format=csv"]
    assert (
        "Anna Example" in texts["time-entries"]
        and "61.50 USD" in texts["projects"]
        and "9876.00 USD" in texts["reports"]
    )
    for page, text in texts.items():
        assert "note 0" not in text and "note unbilled" not in text and marker("ALFA", "entry") not in text, page


def test_summary_has_hours_without_people(world, alfa, billed, portal_as):
    choose(alfa, time_detail="summary")
    browser = portal_as("ALFA", "native")
    assert "80.00h" not in pages(browser)["time-entries"]  # still a draft
    set_status(billed, "sent")
    texts = pages(browser)
    assert "80.00h" in texts["time-entries"] and "80.00h" in texts["projects"] and "80.0<" in texts["dashboard"]
    for page, text in texts.items():
        for hidden in ("Anna", "Boris", "note 0", "87.0", "85.0", "10.00h", "2026-11-03", "Time by Date", *INTERNAL):
            assert hidden not in text, (page, hidden)
    approval = browser.get(f"/client-portal/approvals/{world['ALFA'].approval_id}").text
    assert marker("ALFA", "approval") in approval  # the request itself is shown, without the note and the times
    assert marker("ALFA", "entry") not in approval and "Start Time" not in approval
    # Neither can the hours of one day be asked for
    assert "80.00h" in browser.get("/client-portal/time-entries?date_from=2026-11-05&date_to=2026-11-05").text


def test_every_entry_of_issued_invoices(alfa, billed, portal_as):
    choose(alfa, time_detail="detailed")
    browser = portal_as("ALFA", "native")
    assert "No time entries found" in pages(browser)["time-entries"]
    set_status(billed, "issued")
    texts = pages(browser)
    for shown in ("80.00h", "Anna Example", "Boris Example", "Anna note 0", "INV-HOURS"):
        assert shown in texts["time-entries"], shown
    for page, text in texts.items():
        for hidden in ("unbilled", marker("ALFA", "entry"), "87.0", "85.0", *INTERNAL):
            assert hidden not in text, (page, hidden)
    assert "20.00h" in browser.get("/client-portal/time-entries?date_from=2026-11-03&date_to=2026-11-03").text
    set_status(billed, "cancelled")
    assert "No time entries found" in pages(browser)["time-entries"]


def test_hours_belong_to_the_client_of_the_invoice(world, alfa, billed, portal_as):
    beta = db.session.get(type(alfa), world["BETA"].client_id)
    for client in (alfa, beta):
        choose(client, time_detail="detailed")
    set_status(billed, "sent")
    project = db.session.get(Project, world["ALFA"].project_id)
    project.client_id, project.name = beta.id, "Renamed by the new client"
    db.session.commit()
    before, after = (pages(portal_as(code, "native"))["time-entries"] for code in ("ALFA", "BETA"))
    assert "80.00h" in before and "Renamed by the new client" not in before
    assert "No time entries found" in after and "Anna" not in after


def test_hours_are_those_on_the_lines_of_the_invoice(world, alfa, admin_user, portal_as, api_as):
    """Hours covered by a prepaid plan are on no line, and a line counts each entry in hundredths of an hour."""
    alfa.prepaid_hours_monthly = Decimal(10)
    project = db.session.get(Project, world["ALFA"].project_id)
    for day, minutes in enumerate((360, 360, 480, 20, 20, 20)):
        start = START + timedelta(days=day)
        end = start + timedelta(minutes=minutes)
        TimeEntryFactory(user_fk=admin_user, project_fk=project, start_time=start, end_time=end)
    invoice = InvoiceFactory(project_fk=project, created_by=admin_user.id)
    invoice.created_at = START  # the draft takes the hours logged after it
    invoice.period_start, invoice.period_end = START.date(), START.date() + timedelta(days=9)
    InvoiceTimeService().add_new_entries(invoice)
    db.session.commit()
    set_status(invoice, "sent")
    assert sum(item.quantity for item in invoice.items) == Decimal("10.99")  # 2 of the second day, 8 and 3 x 0.33
    # Links of older invoices keep the hours as they were tracked
    InvoiceTimeLink.query.filter_by(hours=Decimal("0.33")).update({"hours": Decimal("0.3333")})
    db.session.commit()

    browser, api = portal_as("ALFA", "native"), api_as("ALFA")
    for detail in ("summary", "detailed"):
        choose(alfa, time_detail=detail)
        texts = pages(browser)
        assert "10.99h" in texts["time-entries"] and "10.99" in texts["reports?format=csv"], detail
        rows = api.get(f"{API_PREFIX}/time-entries").json["time_entries"]
        assert round(sum(row["duration_hours"] for row in rows), 2) == 10.99, detail


@pytest.mark.parametrize(
    "view, events",
    [
        ({}, {"activity", "comment", "timer"}),
        ({"show_time_entries": False}, {"comment"}),
        ({"time_detail": "summary"}, {"comment"}),
        ({"time_detail": "detailed"}, {"comment"}),
        ({"show_projects": False}, {"timer"}),
    ],
)
def test_feed_tells_no_more_than_the_pages(world, alfa, admin_user, portal_as, view, events):
    entry_id = db.session.get(Project, world["ALFA"].project_id).time_entries.first().id
    timer = Activity(user_id=admin_user.id, action="stopped", entity_type="time_entry", entity_id=entry_id)
    timer.description = marker("ALFA", "timer")
    db.session.add(timer)
    db.session.commit()
    choose(alfa, **view)
    text = portal_as("ALFA", "native").get("/client-portal/activity").text
    assert {name for name in ("activity", "comment", "timer") if marker("ALFA", name) in text} == events


@pytest.mark.parametrize(
    "detail, rows, hours, notes",
    [(None, 10, 87, True), ("summary", 1, 80, False), ("detailed", 8, 80, True)],
)
def test_portal_api_follows_the_choice(alfa, billed, api_as, detail, rows, hours, notes):
    set_status(billed, "sent")
    choose(alfa, time_detail=detail)
    response = api_as("ALFA").get(f"{API_PREFIX}/time-entries")
    entries = response.get_json()["time_entries"]
    assert (len(entries), sum(entry["duration_hours"] for entry in entries)) == (rows, hours)
    assert ("Boris note 0" in response.text) is notes
    assert ("unbilled" in response.text) is (detail is None)
    assert set(entries[0]) == {"id", "project_id", "duration_hours", "notes", "billable", "start_time", "end_time"}
