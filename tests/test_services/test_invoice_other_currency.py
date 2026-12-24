"""An invoice in another currency than its hours, expenses and project costs.

Amounts are converted at the rate of the invoice's date, which stays with the invoice. Without a rate nothing is
created or changed. While clients and projects have no currency, everything works as before.
"""

import io
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
import requests
from factories import ClientFactory, ExpenseFactory, PrepaymentFactory, ProjectFactory, TimeEntryFactory
from pypdf import PdfReader

from app import db
from app.integrations import frankfurter
from app.models import (
    ApiToken,
    ExchangeRate,
    Invoice,
    InvoiceItem,
    InvoiceTimeLink,
    ProjectCost,
    RecurringInvoice,
    Settings,
    TimeEntry,
)
from app.services.credit_note_service import CreditNoteService
from app.services.currency_service import CurrencyService
from app.services.invoice_correction_service import InvoiceCorrectionService
from app.services.invoice_costs_service import InvoiceCostsService
from app.services.invoice_service import InvoiceService
from app.services.invoice_time_service import InvoiceTimeService
from app.services.payment_service import PaymentService
from app.utils.cache import get_cache
from app.utils.invoice_currency import default_currency_for_client
from app.utils.invoice_pdf_html import build_context
from app.utils.scheduled_tasks import generate_recurring_invoices
from app.utils.xrechnung import build_xrechnung_ubl_invoice_xml

pytestmark = [pytest.mark.integration, pytest.mark.invoices]

DAY, TODAY = date(2026, 12, 18), date(2026, 12, 22)


@pytest.fixture(autouse=True)
def tuesday(time_freezer):
    """Today is Tuesday, 22 December 2026; the invoices are of the Friday before."""
    time_freezer("2026-12-22 12:00:00")
    get_cache().clear()


def _rate(rate="2.5857", base="USD", quote="GEL", day=DAY):
    saved = CurrencyService.save_manual_rate(base, quote, day, rate, replace=True, confirmed=True)
    assert saved["success"]
    db.session.commit()


def _project(currency="USD", rate=100, client=None):
    client = client or ClientFactory(default_hourly_rate=None)
    db.session.flush()
    return ProjectFactory(client_id=client.id, currency_code=currency, hourly_rate=rate and Decimal(rate))


def _hours(owner, project, *hours):
    start = datetime(2026, 12, 14, 9)
    for number, value in enumerate(hours):
        end = start + timedelta(hours=float(value))
        TimeEntryFactory(user_fk=owner, project_fk=project, start_time=start, end_time=end, notes=f"Work {number}")
        start += timedelta(days=1)
    db.session.commit()
    return project


def _taxi(owner, project, amount=270, currency="GEL"):
    values = {"title": "Taxi", "amount": Decimal(amount), "currency_code": currency, "status": "approved"}
    expense = ExpenseFactory(user_fk=owner, project_fk=project, billable=True, expense_date=DAY, **values)
    db.session.commit()
    return expense


def _form(*projects, **values):
    return {
        "client_id": projects[0].client_id,
        "period": "all",
        "project_ids": [project.id for project in projects],
        "projects_touched": "1",
        "hours_layout": "project",
        "issue_date": DAY.isoformat(),
        "due_date": "2027-01-17",
        "tax_rate": "0",
        **values,
    }


def _create(browser, *projects, **values):
    """Create an invoice in step 1. Returns it, or the page that says why it was not created."""
    answer = browser.post("/invoices/new", data=_form(*projects, **values))
    if answer.status_code == 302:
        return Invoice.query.order_by(Invoice.id.desc()).first()
    page = answer.get_data(as_text=True)
    assert (answer.status_code, Invoice.query.count()) == (409, 0), re.findall('data-toast-message="([^"]*)"', page)
    return page


def _prices(invoice):
    return [str(item.unit_price) for item in invoice.items.order_by(InvoiceItem.position, InvoiceItem.id)]


@pytest.mark.parametrize(
    "project_currency, amount, expense_currency, tax, billed, total",
    [
        ("USD", 270, "GEL", 0, "104.42", "1104.42"),
        ("USD", 270, "GEL", 18, "104.42", "1303.22"),
        ("USD", 270, "EUR", 0, "289.12", "1289.12"),  # through the common currency of both rates
        ("USD", 270, "USD", 0, "270.00", "1270.00"),
        (None, 270, "GEL", 0, "270.00", "1270.00"),  # no currency on the project: as before
    ],
)
def test_expense_in_another_currency(
    app, admin_user, admin_authenticated_client, project_currency, amount, expense_currency, tax, billed, total
):
    _rate()
    _rate("1.070812545", "EUR", "USD")
    project = _hours(admin_user, _project(project_currency), 10)
    expense = _taxi(admin_user, project, amount, expense_currency)

    invoice = _create(admin_authenticated_client, project, currency_code="USD", tax_rate=tax)

    assert [str(row.total_amount) for row in invoice.billed_expenses()] == [billed]
    assert str(invoice.total_amount) == total
    assert (expense.total_amount, expense.currency_code) == (amount, expense_currency)  # the expense keeps its own
    page = admin_authenticated_client.get(f"/invoices/{invoice.id}").get_data(as_text=True)
    assert billed in page
    converted = project_currency is not None and expense_currency != "USD"
    assert ("1 USD = 2.5857 GEL" in page) is (converted and expense_currency == "GEL")
    assert ("billed as it is" in page) is (project_currency is None)


@pytest.mark.parametrize("bank, day", [(None, DAY), (None, date(2026, 12, 23)), ("NBG", DAY)])
def test_nothing_is_created_without_a_rate(app, admin_user, admin_authenticated_client, monkeypatch, bank, day):
    """No bank is chosen, the day is still to come, or the bank does not answer: a person enters the rates."""
    asked = []

    def silent(url, **options):
        asked.append(url)
        raise requests.Timeout("no answer")

    monkeypatch.setattr(frankfurter.requests, "get", silent)
    settings = Settings.get_settings()
    settings.exchange_rate_provider, settings.exchange_rate_pivot = bank, bank and "GEL"
    project = _hours(admin_user, _project("USD"), 10)
    expense = _taxi(admin_user, project)
    values = {"currency_code": "EUR", "issue_date": day.isoformat()}

    # A rate left in the form from before EUR was chosen does not count
    page = _create(admin_authenticated_client, project, **values, fx_rate_GEL="2.5857", fx_pair_GEL="USD/GEL")

    assert 'name="fx_rate_USD"' in page and page.count("autofocus") == 1  # fields to enter them, on the same page
    assert f"No exchange rate from GEL, USD to EUR on {day}. Enter it below." in page
    assert ("The bank has no rate for this day yet, or it did not answer." in page) is bool(bank)
    assert expense.invoice_id is None
    values.update(fx_rate_USD="1.07", fx_pair_USD="EUR/USD", fx_rate_GEL="2.7688", fx_pair_GEL="EUR/GEL")
    for code in ("USD", "GEL"):  # of the hours, of the expense
        huge = {**values, f"fx_rate_{code}": "900000", f"fx_pair_{code}": f"{code}/EUR"}
        assert "The amounts are too large in EUR. Check the exchange rate." in _create(
            admin_authenticated_client, project, **huge
        )
    invoice = _create(admin_authenticated_client, project, **values)
    assert str(invoice.total_amount) == "1032.12"  # 10 hours at 93.46 and 97.52
    assert ExchangeRate.query.count() == 0  # entered for this invoice only: other invoices do not get them
    assert len(asked) == (1 if bank else 0)


@pytest.mark.parametrize(
    "code, side, typed, error, total",
    [
        ("GEL", "USD/GEL", "0", "greater than 0", None),
        # Compared the way round it was entered
        ("GEL", "USD/GEL", "25.857", "by more than 10% from the rate of 2026-12-18: 1 USD = 2.5857 GEL.", None),
        ("GEL", "GEL/USD", "0.5", "by more than 10% from the rate of 2026-12-18: 1 GEL = 0.38674 USD.", None),
        ("GEL", "USD/GEL", "2.6000", None, "1103.85"),  # 270 / 2.6
        ("EUR", "EUR/USD", "1.07", None, "1288.90"),  # 270 * 1.07: offered the way round that rates are published
    ],
)
def test_changed_rate_is_checked_and_used_for_this_invoice_only(
    app, admin_user, admin_authenticated_client, code, side, typed, error, total
):
    _rate()
    project = _hours(admin_user, _project("USD"), 10)
    _taxi(admin_user, project, currency=code)
    values = {"currency_code": "USD", f"fx_rate_{code}": typed, f"fx_pair_{code}": side}
    shown = admin_authenticated_client.post("/invoices/step-1/summary", json=_form(project, currency_code="USD"))
    offered = {"GEL": "USD/GEL", "EUR": "EUR/USD"}[code]
    assert f'<option value="{offered}" selected>' in shown.get_json()["html"]["rates"]

    created = _create(admin_authenticated_client, project, **values)

    if error:
        assert error in created and "There is no exchange rate" not in created
        return
    assert str(created.total_amount) == total
    assert CurrencyService.find_rate("USD", "GEL", DAY).rate == Decimal("2.5857")


def test_costs_on_one_line_are_converted_one_by_one(app, admin_user, admin_authenticated_client):
    _rate()
    project = _project("USD")
    costs = [
        ProjectCost(project.id, admin_user.id, f"Hosting {n}", "services", 10, DAY, currency_code="GEL") for n in "12"
    ]
    db.session.add_all(costs)
    db.session.commit()

    invoice = _create(admin_authenticated_client, project, currency_code="USD", costs_layout="one_line")

    assert _prices(invoice) == ["7.74"]  # 3.87 twice; 20 GEL at once would be 7.73
    InvoiceCostsService().remove_cost(invoice, costs[1])
    assert (_prices(invoice), str(invoice.total_amount)) == (["3.87"], "3.87")


@pytest.mark.parametrize(
    "rates, quantity, discount, lines, total",
    [
        ({}, "1.33", 0, ["343.90"] * 3, "1031.70"),
        (None, "1.33", 0, ["343.90"] * 3, "1031.69"),  # as before: the total of unrounded lines
        ({}, "1.33", 10, ["309.51"] * 3, "928.53"),
    ],
)
def test_lines_add_up_to_the_total(app, admin_user, rates, quantity, discount, lines, total):
    from app.integrations.peppol import PeppolParty, build_peppol_ubl_invoice_xml
    from app.utils.cii_invoice import CIIParty, build_cii_invoice_xml
    from app.utils.fatturapa import _collect_lines

    project = _project("USD")
    invoice = Invoice("INV-1", project.id, "Client", DAY, admin_user.id, project.client_id, currency_code="GEL")
    invoice.fx_rates = rates
    db.session.add(invoice)
    db.session.flush()
    for _line in range(3):
        db.session.add(InvoiceItem(invoice.id, "Work", quantity, "258.57", discount_percent=discount))
    invoice.calculate_totals()
    db.session.commit()

    assert [str(item.total_amount) for item in invoice.items] == lines
    assert str(invoice.total_amount) == total
    if rates is not None:
        assert CreditNoteService.create_full_credit(invoice, admin_user.id).total_amount == Decimal(total)
        party = {"name": "Example", "country_code": "DE"}
        ubl, _hash = build_peppol_ubl_invoice_xml(
            invoice,
            PeppolParty(endpoint_id="1", endpoint_scheme_id="0088", **party),
            PeppolParty(endpoint_id="2", endpoint_scheme_id="0088", **party),
        )
        cii, _hash = build_cii_invoice_xml(invoice, CIIParty(**party), CIIParty(**party))
        assert ubl.count(f">{lines[0]}</") == cii.count(f">{lines[0]}</") == 3
        assert sum(Decimal(str(line["line_total"])) for line in _collect_lines(invoice)) == Decimal(total)


@pytest.mark.parametrize("mixed, total", [(False, "1104.42"), (True, "1540.00")])
def test_draft_made_before_there_were_rates(app, admin_user, admin_authenticated_client, mixed, total):
    """It starts to convert only when nothing on it was added as it is."""
    _rate()
    project = _hours(admin_user, _project(None), 10)
    invoice = _create(admin_authenticated_client, project, currency_code="USD")
    if mixed:
        InvoiceCostsService().add_to_draft(invoice, [_taxi(admin_user, project)], [], None)
    project.currency_code = "USD"
    db.session.commit()

    InvoiceCostsService().add_to_draft(invoice, [_taxi(admin_user, project)], [], None)
    db.session.commit()

    assert (str(invoice.total_amount), invoice.fx_rates is None) == (total, mixed)
    page = admin_authenticated_client.get(f"/invoices/{invoice.id}").get_data(as_text=True)
    assert ("Amounts in GEL were added without conversion" in page) is mixed
    if mixed:
        InvoiceTimeService().add_manual_line(invoice, "Setup", 1, 50)
        _save_step_one(admin_authenticated_client, invoice, [project], renew_rates="1")
        assert str(invoice.total_amount) == "1258.84"  # 1000.00, 104.42 twice and 50.00 typed by hand


def test_issued_invoice_keeps_its_rates(app, admin_user, admin_authenticated_client):
    _rate()
    project = _hours(admin_user, _project("USD"), 10)
    _taxi(admin_user, project)
    invoice = _create(admin_authenticated_client, project, currency_code="USD")
    InvoiceService().transition_status(invoice, "sent", actor_id=admin_user.id)
    _rate("2.7000")

    pdf = admin_authenticated_client.get(f"/invoices/{invoice.id}/export/pdf").data
    text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages)
    assert "Exchange rate: 1 USD = 2.5857 GEL (18.12.2026)" in text
    table = admin_authenticated_client.get(f"/invoices/{invoice.id}/export/csv").get_data(as_text=True)
    template = " ".join(str(row.total) for row in build_context(invoice)["rows"])  # of an HTML template for the PDF
    project.client_obj.leitweg_id = "991-01234-56"
    xml, _hash = build_xrechnung_ubl_invoice_xml(invoice, Settings.get_settings(), project.client_obj)
    for document in (text, table, template, xml):
        assert "104.42" in document and "270.0" not in document
    admin_authenticated_client.get(f"/invoices/{invoice.id}/duplicate")
    copy = Invoice.query.order_by(Invoice.id.desc()).first()
    assert copy.fx_rates == {}  # what is added to a copy gets the rate of its own date
    invoice.calculate_totals()
    assert str(invoice.total_amount) == "1104.42"
    reissued = InvoiceCorrectionService().reissue(invoice, "Wrong address", admin_user.id)
    assert (str(reissued.total_amount), reissued.rate_lines) == ("1104.42", invoice.rate_lines)
    InvoiceService().transition_status(reissued, "issued", actor_id=admin_user.id)
    note = CreditNoteService.create_full_credit(reissued, admin_user.id)
    assert [str(line.total_amount) for line in note.items] == ["1000.00", "104.42"]  # the taxi as it was billed
    assert str(note.total_amount) == "1104.42"


def test_expense_on_a_draft_is_not_changed_without_a_rate(app, admin_user, admin_authenticated_client, invoices_api):
    _rate()
    project = _hours(admin_user, _project("USD"), 10)
    expense = _taxi(admin_user, project)
    invoice = _create(admin_authenticated_client, project, currency_code="USD")
    values = {"title": "Taxi", "category": "travel", "amount": "100", "expense_date": DAY.isoformat()}
    values.update(currency_code="CHF", project_id=project.id, client_id=project.client_id, billable="on")

    page = admin_authenticated_client.post(f"/expenses/{expense.id}/edit", data=values, follow_redirects=True)
    assert (expense.currency_code, expense.amount) == ("GEL", 270)
    assert '<option value="CHF" selected>' in page.get_data(as_text=True)  # the choice is not lost

    _rate("1.25", "CHF", "USD")
    admin_authenticated_client.post(f"/expenses/{expense.id}/edit", data=values)
    assert str(invoice.total_amount) == "1125.00"

    refused = invoices_api.patch(f"/api/v1/expenses/{expense.id}", json={"currency_code": "GBP"})
    assert (refused.status_code, refused.get_json()["error_code"]) == (409, "fx_rate_missing")
    assert refused.get_json()["details"] == {"from": ["GBP"], "to": "USD", "date": DAY.isoformat()}
    assert invoices_api.patch(f"/api/v1/expenses/{expense.id}", json={"amount": "200"}).status_code == 200
    assert str(invoice.total_amount) == "1250.00"
    assert invoices_api.patch(f"/api/v1/expenses/{expense.id}", json={"currency_code": None}).status_code == 400

    admin_authenticated_client.post(f"/expenses/{expense.id}/delete")
    assert (invoice.expenses.count(), str(invoice.total_amount)) == (0, "1000.00")


def test_cost_on_a_draft_is_not_changed_without_a_rate(app, admin_user, admin_authenticated_client, invoices_api):
    _rate()
    project = _project("USD")
    cost = ProjectCost(project.id, admin_user.id, "Hosting", "services", 270, DAY, currency_code="GEL")
    db.session.add(cost)
    db.session.commit()
    invoice = _create(admin_authenticated_client, project, currency_code="USD")
    values = {"description": "Hosting", "category": "services", "amount": "270", "cost_date": DAY.isoformat()}

    page = admin_authenticated_client.post(
        f"/projects/{project.id}/costs/{cost.id}/edit", data={**values, "billable": "on", "currency_code": "CHF"}
    )
    refused = invoices_api.patch(f"/api/v1/project-costs/{cost.id}", json={"currency_code": "CHF"})

    assert "No exchange rate from CHF to USD on 2026-12-18" in page.get_data(as_text=True)
    assert (refused.status_code, refused.get_json()["error_code"]) == (409, "fx_rate_missing")
    assert (cost.currency_code, invoice.fx_rates.keys()) == ("GEL", {"GEL"})


@pytest.mark.parametrize(
    "last_invoice, projects, client, expected",
    [
        ("EUR", ["USD"], "CHF", "EUR"),
        (None, ["USD", "USD"], "CHF", "USD"),
        (None, ["USD", "GEL"], "CHF", "CHF"),
        (None, [None], None, "EUR"),  # the setting
    ],
)
def test_currency_of_a_new_invoice(app, admin_user, last_invoice, projects, client, expected):
    owner = ClientFactory(currency_code=client)
    chosen = [_project(code, client=owner) for code in projects]
    if last_invoice:
        db.session.add(Invoice("INV-1", chosen[0].id, "C", DAY, admin_user.id, owner.id, currency_code=last_invoice))
        db.session.flush()

    assert default_currency_for_client(owner.id, Settings(currency="EUR"), chosen) == expected


# --- hours ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "projects, client_rate, currency, prices, total",
    [
        ([("USD", 100, [10])], None, "GEL", ["258.57"], "2585.70"),
        ([("USD", 100, [10]), ("EUR", 100, [10])], None, "EUR", ["93.39", "100.00"], "1933.90"),
        ([("USD", None, [10])], (50, "EUR"), "USD", ["53.54"], "535.40"),  # the client's rate is in its currency
        ([(None, 100, [10])], None, "GEL", ["100.00"], "1000.00"),  # no currency on the project: as before
    ],
)
def test_hours_are_converted_as_step_one_shows_them(
    app, admin_user, admin_authenticated_client, projects, client_rate, currency, prices, total
):
    _rate()
    _rate("2.7688", "EUR", "GEL")
    _rate("0.9338847154", "USD", "EUR")
    rate, code = client_rate or (None, None)
    client = ClientFactory(default_hourly_rate=rate and Decimal(rate), currency_code=code)
    chosen = [_hours(admin_user, _project(code, rate, client), *hours) for code, rate, hours in projects]

    body = _form(*chosen, currency_code=currency)
    shown = admin_authenticated_client.post("/invoices/step-1/summary", json=body).get_json()
    invoice = _create(admin_authenticated_client, *chosen, currency_code=currency)

    # Lines follow the names of the projects
    assert (sorted(_prices(invoice)), str(invoice.total_amount)) == (sorted(prices), total)
    assert f"{total} {currency}" in shown["html"]["summary"].replace(",", "")


@pytest.mark.parametrize(
    "project_currency, rate, named",
    [
        ("USD", None, "Set the currency of the client Example first."),  # the client's rate, in no currency
        (None, 100, "Set the currency of the project Second or of its client first."),
    ],
)
def test_unknown_currency_is_asked_for(app, admin_user, admin_authenticated_client, project_currency, rate, named):
    _rate()
    client = ClientFactory(name="Example", default_hourly_rate=Decimal("50"))
    first, second = _project("USD", client=client), _project(project_currency, rate, client)
    second.name = "Second"
    for project in (first, second):
        _hours(admin_user, project, 1)

    assert named in _create(admin_authenticated_client, first, second, currency_code="GEL")


def _new_entries(browser, invoice, project, entry):
    InvoiceTimeService().add_new_entries(invoice, [entry.id])


def _regroup(browser, invoice, project, entry):
    _new_entries(browser, invoice, project, entry)
    InvoiceTimeService().rebuild_lines(invoice, "detailed")


def _api_add_time(browser, invoice, project, entry):
    body = {"time_entry_ids": [entry.id], "replace_existing": False}
    return browser.post(f"/api/v1/invoices/{invoice.id}/generate-from-time", json=body)


def _api_create(browser, invoice, project, entry):
    body = {"project_id": project.id, "time_entry_ids": [entry.id], "issue_date": DAY.isoformat()}
    return browser.post("/api/v1/invoices/from-time-entries", json=body)


def _api_unbilled(browser, invoice, project, entry):
    return browser.post(f"/api/v1/clients/{project.client_id}/invoice-unbilled")


def _api_recurring(browser, invoice, project, entry):
    template = _template(project, invoice.created_by)
    return browser.post(f"/api/v1/recurring-invoices/{template.id}/generate", json={"force": True})


def _template(project, owner_id, **values):
    template = RecurringInvoice(
        "Retainer", project.id, project.client_id, "monthly", TODAY, owner_id, currency_code="GEL", **values
    )
    db.session.add(template)
    db.session.commit()
    return template


@pytest.fixture
def invoices_api(user, client_with_token):
    """A test client with an API token of somebody who may create invoices."""
    user.role = "admin"
    scopes = ("invoices", "recurring_invoices", "clients", "expenses", "projects")
    ApiToken.query.one().scopes = "read:invoices," + ",".join(f"write:{scope}" for scope in scopes)
    db.session.commit()
    return client_with_token


def _draft_and_new_hour(user):
    """A draft in GEL with one hour at 100 USD, and one more hour that is not on it yet.

    The client has a project in GEL too, so its hours of both are billed in GEL, its own currency.
    """
    client = ClientFactory(default_hourly_rate=None, currency_code="GEL", custom_fields={"currency": "GEL"})
    project = _hours(user, _project("USD", client=client), 1)
    entry = TimeEntry.query.one()
    invoice = InvoiceService().create_invoice_from_time_entries(project.id, [entry.id], user.id, DAY)["invoice"]
    invoice.period_start, invoice.period_end = date(2026, 12, 1), date(2026, 12, 31)
    _hours(user, _project("GEL", client=client), 1)
    _hours(user, project, 1)
    entry = TimeEntry.query.order_by(TimeEntry.id.desc()).first()
    entry.created_at = datetime.now() + timedelta(days=1)
    return project, invoice, entry


@pytest.mark.parametrize("add", [_new_entries, _regroup, _api_add_time, _api_create, _api_unbilled, _api_recurring])
def test_hours_added_in_any_way_are_converted(app, user, invoices_api, add):
    _rate()
    _rate(day=TODAY)
    project, invoice, entry = _draft_and_new_hour(user)
    _rate("2.7000")  # the draft keeps the rate it has

    add(invoices_api, invoice, project, entry)

    entry_line = InvoiceItem.query.join(InvoiceTimeLink).filter(InvoiceTimeLink.time_entry_id == entry.id).one()
    expected = "270.00" if add is _api_create else "258.57"  # a new invoice of that day
    assert str(entry_line.unit_price) == expected


@pytest.mark.parametrize("add", [_api_add_time, _api_create, _api_unbilled, _api_recurring])
def test_api_refuses_hours_without_a_rate(app, user, invoices_api, add):
    _rate()
    project, invoice, entry = _draft_and_new_hour(user)
    invoice.fx_rates = {}
    ExchangeRate.query.delete()
    db.session.commit()

    answer = add(invoices_api, invoice, project, entry)

    day = DAY if add in (_api_add_time, _api_create) else TODAY
    assert (answer.status_code, answer.get_json()["error_code"]) == (409, "fx_rate_missing")
    assert answer.get_json()["details"] == {"from": ["USD"], "to": "GEL", "date": day.isoformat()}
    assert (Invoice.query.count(), InvoiceItem.query.count(), InvoiceTimeLink.query.count()) == (1, 1, 1)


def test_recurring_invoice_waits_for_the_rate(app, user, time_freezer, monkeypatch):
    """The last invoice of a contract is made as soon as there is a rate, also after the end date."""
    letters = []
    monkeypatch.setattr("app.utils.email.send_email", lambda *args, **kwargs: letters.append(args))
    template = _template(_hours(user, _project("USD"), 10), user.id, end_date=TODAY, client_name="Example")

    generate_recurring_invoices()
    time_freezer("2026-12-23 12:00:00")
    generate_recurring_invoices()

    assert (Invoice.query.count(), template.is_active, template.next_run_date) == (0, True, TODAY)
    assert [(subject, to) for subject, to, *_rest in letters] == [
        ("Recurring invoice Retainer was not created", user.email)
    ]
    assert "Generate Now" in letters[0][2]

    _rate(day=date(2026, 12, 23))
    generate_recurring_invoices()
    time_freezer("2027-01-22 12:00:00")
    generate_recurring_invoices()

    assert [str(invoice.total_amount) for invoice in Invoice.query] == ["2585.70"]
    assert template.is_active is False


# --- another currency, date or rate for a draft ---------------------------------------------------


def _save_step_one(browser, invoice, projects, **values):
    """Save step 1 of a draft with these values changed. Its preview must show the total that is saved."""
    values = {"currency_code": invoice.currency_code, "issue_date": invoice.issue_date.isoformat(), **values}
    period = {"period_start": str(invoice.period_start), "period_end": str(invoice.period_end)}
    values.update(period="custom", **period)
    form = _form(*projects, **values)
    shown = browser.post("/invoices/step-1/summary", json={**form, "invoice_id": invoice.id}).get_json()
    answer = browser.post(f"/invoices/{invoice.id}/step-1", data=form)
    if answer.status_code == 302:
        assert f"{invoice.total_amount} {invoice.currency_code}" in shown["html"]["summary"].replace(",", "")
    return answer


def _save_by_api(browser, invoice, projects, **values):
    """Save the same values as an integration does."""
    return browser.patch(f"/api/v1/invoices/{invoice.id}", json=values)


@pytest.mark.parametrize(
    "save, change, prices, expense, total",
    [
        (_save_step_one, {"currency_code": "USD"}, ["100.00", "110.00", "20.00", "38.67"], "100.00", "345.46"),
        (_save_step_one, {"currency_code": "EUR"}, ["93.39", "102.73", "18.68", "36.12"], "93.39", "322.64"),
        (_save_step_one, {"issue_date": "2026-12-19"}, ["258.51", "284.43", "51.70", "100.00"], "258.51", "893.15"),
        (_save_by_api, {"currency_code": "USD"}, ["100.00", "110.00", "20.00", "38.67"], "100.00", "345.46"),
    ],
)
def test_draft_takes_another_currency_or_date(
    app, admin_user, admin_authenticated_client, invoices_api, save, change, prices, expense, total
):
    """Untouched amounts come from their originals. What was typed by hand is multiplied, or stays on another date."""
    for day, rate in ((DAY, "2.5857"), (date(2026, 12, 19), "2.5851")):
        _rate(rate, day=day)
        _rate("2.7688", "EUR", "GEL", day)
        _rate("0.9338847154", "USD", "EUR", day)
    client = ClientFactory(default_hourly_rate=None)
    projects = [_hours(admin_user, _project("USD", client=client), 1) for _number in range(2)]
    db.session.add(ProjectCost(projects[0].id, admin_user.id, "Hosting", "services", 20, DAY, currency_code="USD"))
    taxi = _taxi(admin_user, projects[0], 100, "USD")
    invoice = _create(admin_authenticated_client, *projects, currency_code="GEL")
    edited = invoice.items.filter_by(kind="time").order_by(InvoiceItem.id.desc()).first()
    edited.unit_price, edited.price_edited = Decimal("284.43"), True  # 110 USD
    InvoiceTimeService().add_manual_line(invoice, "Setup", 1, 100).discount_amount = Decimal("50")
    invoice.discount_amount = Decimal("10")
    db.session.commit()

    browser = admin_authenticated_client if save is _save_step_one else invoices_api
    assert save(browser, invoice, projects, **change).status_code in (200, 302)
    if save is _save_step_one:
        page = browser.get(f"/invoices/{invoice.id}").get_data(as_text=True)
        assert f"amounts converted into {invoice.currency_code}" in page

    assert _prices(invoice) == prices
    assert [str(row.total_amount) for row in invoice.billed_expenses()] == [expense]
    assert str(invoice.total_amount) == total  # with 50 GEL off the last line and 10 GEL off the invoice
    assert (taxi.amount, taxi.currency_code) == (100, "USD")


@pytest.mark.parametrize(
    "typed, price, rate",
    [
        ({}, "110.00", "1 USD = 2.6 GEL"),
        ({"fx_rate_GEL": "0.4", "fx_pair_GEL": "GEL/USD"}, "114.40", "1 GEL = 0.4 USD"),
        ({"renew_rates": "1"}, "110.61", "1 USD = 2.5857 GEL"),
    ],
)
def test_price_typed_by_hand_is_converted_at_the_rate_entered_for_the_invoice(
    app, admin_user, admin_authenticated_client, typed, price, rate
):
    """The rate of the draft counts the other way round too, until another is entered or chosen."""
    _rate()
    project = _hours(admin_user, _project("USD"), 1)
    entered = {"fx_rate_USD": "2.6", "fx_pair_USD": "USD/GEL"}
    invoice = _create(admin_authenticated_client, project, currency_code="GEL", **entered)
    line = invoice.items.one()
    line.unit_price, line.price_edited = Decimal("286.00"), True
    db.session.commit()

    # The page still has the rate of the draft
    _save_step_one(admin_authenticated_client, invoice, [project], currency_code="USD", **entered, **typed)

    assert (_prices(invoice), invoice.fx_rates["GEL"]["text"]) == ([price], rate)


@pytest.mark.parametrize("currencies, project_rate", [(["EUR", "GEL"], 100), (["GEL"], 120)])
def test_price_of_hours_survives_the_way_to_another_currency(
    app, admin_user, admin_authenticated_client, currencies, project_rate
):
    """Neither rounding on the way through EUR nor a new rate of the project changes what 100 USD are."""
    _rate()
    _rate("0.9338847154", "USD", "EUR")
    project = _hours(admin_user, _project("USD"), 10)
    invoice = _create(admin_authenticated_client, project, currency_code="USD")
    project.hourly_rate = project_rate
    db.session.commit()

    for currency in currencies:
        answer = _save_step_one(admin_authenticated_client, invoice, [project], currency_code=currency)
        assert answer.status_code == 302, re.findall('data-toast-message="([^"]*)"', answer.get_data(as_text=True))

    assert (_prices(invoice), str(invoice.total_amount)) == (["258.57"], "2585.70")


def test_draft_waits_for_a_rate_and_keeps_an_entered_one(app, admin_user, admin_authenticated_client, invoices_api):
    project = _hours(admin_user, _project("USD"), 10)
    invoice = _create(admin_authenticated_client, project, currency_code="USD")

    refused = _save_by_api(invoices_api, invoice, [project], currency_code="GEL")
    page = _save_step_one(admin_authenticated_client, invoice, [project], currency_code="GEL")

    assert (refused.status_code, refused.get_json()["error_code"]) == (409, "fx_rate_missing")
    assert page.status_code == 409 and 'name="fx_rate_USD"' in page.get_data(as_text=True)
    assert (invoice.currency_code, str(invoice.total_amount), invoice.fx_rates) == ("USD", "1000.00", {})

    entered = {"fx_rate_USD": "2.6", "fx_pair_USD": "USD/GEL"}
    _save_step_one(admin_authenticated_client, invoice, [project], currency_code="GEL", **entered)
    _rate(day=date(2026, 12, 19))
    _save_by_api(invoices_api, invoice, [project], issue_date="2026-12-19")
    assert (str(invoice.total_amount), *map(str, invoice.rate_lines)) == ("2600.00", "Exchange rate: 1 USD = 2.6 GEL")


@pytest.mark.parametrize(
    "unticked, change, total",
    [(True, {}, "1100.00"), (True, {"issue_date": "2026-12-19"}, "1100.00"), (False, {}, "1000.00")],
)
def test_draft_lets_go_of_what_it_no_longer_bills(app, admin_user, admin_authenticated_client, unticked, change, total):
    """An expense and a cost taken off in step 1, or with their project, need no rate any more."""
    _rate()
    _rate("1.25", "CHF", "USD")
    client = ClientFactory(default_hourly_rate=None)
    projects = [_hours(admin_user, _project("USD", client=client), hours) for hours in (10, 1)]
    cost = ProjectCost(projects[1].id, admin_user.id, "Hosting", "services", 20, DAY, currency_code="CHF")
    db.session.add(cost)
    taxi = _taxi(admin_user, projects[1])
    invoice = _create(admin_authenticated_client, *projects, currency_code="USD")
    assert str(invoice.total_amount) == "1229.42"

    if unticked:
        scope = "|".join(
            map(str, (invoice.period_start, invoice.period_end, ",".join(str(p.id) for p in projects), ""))
        )
        change = {**change, "expenses_costs_shown": "1", "expenses_costs_scope": scope}
        change.update(expense_seen=[taxi.id], cost_seen=[cost.id])
    answer = _save_step_one(admin_authenticated_client, invoice, projects if unticked else projects[:1], **change)

    assert answer.status_code == 302
    assert (str(invoice.total_amount), invoice.fx_rates) == (total, {})
    assert taxi.invoice_id is cost.invoice_id is None
    page = admin_authenticated_client.get(f"/invoices/{invoice.id}").get_data(as_text=True)
    assert ("expenses and project costs updated" in page) is unticked


def _step_one_in_gel(page, api, invoice, entry):
    return page.post(f"/invoices/{invoice.id}/step-1", data=_form(invoice.project, currency_code="GEL"))


def _patch_in_gel(page, api, invoice, entry):
    return api.patch(f"/api/v1/invoices/{invoice.id}", json={"currency_code": "GEL"})


def _add_entry(page, api, invoice, entry):
    return page.post(f"/invoices/{invoice.id}/new-entries/add", json={}, headers={"Accept": "application/json"})


@pytest.mark.parametrize("save", [_step_one_in_gel, _patch_in_gel, _add_entry])
def test_draft_changed_by_somebody_else_meanwhile_is_not_saved(
    app, user, admin_authenticated_client, invoices_api, monkeypatch, save
):
    """Finding a rate may take seconds. A price that was changed in that time must not be written over."""
    _rate()
    project, invoice, entry = _draft_and_new_hour(user)
    invoice.fx_rates = {}
    invoice.currency_code = "EUR" if save is not _add_entry else "GEL"
    db.session.commit()
    find_rate = CurrencyService.find_rate

    def slow(*args, **options):
        db.session.execute(db.update(InvoiceItem).values(unit_price=1).execution_options(synchronize_session=False))
        db.session.commit()
        return find_rate("USD", "GEL", DAY)

    monkeypatch.setattr(CurrencyService, "find_rate", slow)

    answer = save(admin_authenticated_client, invoices_api, invoice, entry)

    assert answer.status_code == 409
    assert "changed" in answer.get_data(as_text=True)
    db.session.rollback()
    assert (_prices(invoice), invoice.fx_rates, InvoiceTimeLink.query.count()) == (["1.00"], {}, 1)


def test_only_the_rates_in_use_are_printed(app, admin_user, admin_authenticated_client):
    """Not that of an expense taken off, nor that of hours or a cost whose line has a price typed by hand."""
    _rate()
    project = _hours(admin_user, _project("USD"), 10)
    other = _hours(admin_user, _project("GEL", client=project.client_obj), 1)
    taxi = _taxi(admin_user, project)
    invoice = _create(admin_authenticated_client, project, other, currency_code="USD")
    line = invoice.items.filter(InvoiceItem.unit_price < 50).one()
    InvoiceTimeService().update_line(invoice, line, {"unit_price": "40"})
    assert [str(line) for line in invoice.rate_lines] == ["Exchange rate: 1 USD = 2.5857 GEL (18.12.2026)"]
    cost = ProjectCost(project.id, admin_user.id, "Hosting", "services", 20, DAY, currency_code="CHF")
    cost.invoice_id = invoice.id
    db.session.add(cost)
    line = InvoiceTimeService().add_manual_line(invoice, "Hosting", 1, 25)

    InvoiceCostsService().link_old_costs(invoice, {cost.id: line.id})
    InvoiceCostsService().remove_expense(invoice, taxi)
    db.session.commit()

    page = admin_authenticated_client.get(f"/invoices/{invoice.id}")
    assert page.status_code == 200 and "2.5857" not in page.get_data(as_text=True)
    InvoiceService().transition_status(invoice, "sent", actor_id=admin_user.id)
    assert (invoice.rate_lines, invoice.fx_rates) == ([], {})


def test_corrected_rate_is_offered_to_a_draft(app, admin_user, admin_authenticated_client):
    _rate("25.857")
    project = _hours(admin_user, _project("USD"), 10)
    invoice = _create(admin_authenticated_client, project, currency_code="GEL")
    assert str(invoice.total_amount) == "25857.00"
    _rate("2.5857")

    page = admin_authenticated_client.get(f"/invoices/{invoice.id}").get_data(as_text=True)
    assert "is now 1 USD = 2.5857 GEL; this draft uses 1 USD = 25.857 GEL" in page
    assert "100.00 USD" in page and "billed as 2585.70 GEL" in page  # the rate of the hours, as they were entered
    step_one = admin_authenticated_client.get(f"/invoices/{invoice.id}/step-1?renew_rates=1").get_data(as_text=True)
    assert 'name="renew_rates" value="1"' in step_one
    _save_step_one(admin_authenticated_client, invoice, [project], renew_rates="1")
    assert str(invoice.total_amount) == "2585.70"


def test_reissue_in_another_currency_can_be_paid_in_it(app, admin_user, admin_authenticated_client):
    _rate()
    project = _hours(admin_user, _project("USD"), 10)
    issued = _create(admin_authenticated_client, project, currency_code="USD")
    InvoiceService().transition_status(issued, "sent", actor_id=admin_user.id)
    draft = InvoiceCorrectionService().reissue(issued, "Wrong currency", admin_user.id)
    db.session.commit()

    _save_step_one(admin_authenticated_client, draft, [project], currency_code="GEL")
    InvoiceService().transition_status(draft, "sent", actor_id=admin_user.id)
    paid = PaymentService().create_payment(draft.id, Decimal("2585.70"), TODAY, admin_user.id, "GEL")

    assert paid["success"], paid
    assert (draft.status, issued.currency_code, str(issued.total_amount)) == ("paid", "USD", "1000.00")


def test_converted_draft_is_paid_from_the_prepayment_in_its_new_currency(app, admin_user, admin_authenticated_client):
    """The PDF prints the rate under what the prepayment paid, and not over it"""
    _rate()
    project = _hours(admin_user, _project("USD"), 10)
    dollars, laris = (
        PrepaymentFactory(client=project.client_obj, amount="9000", currency_code=code) for code in ("USD", "GEL")
    )
    db.session.commit()
    invoice = _create(admin_authenticated_client, project, currency_code="USD")
    assert invoice.prepayment_id == dollars.id

    InvoiceService().update_invoice(invoice.id, admin_user.id, currency_code="GEL")
    assert (invoice.prepayment_id, str(invoice.total_amount)) == (laris.id, "2585.70")
    InvoiceService().transition_status(invoice, "issued", actor_id=admin_user.id)
    db.session.commit()
    assert (invoice.status, str(invoice.prepayment_drawn)) == ("paid", "2585.70")

    heights = {}
    pdf = admin_authenticated_client.get(f"/invoices/{invoice.id}/export/pdf").data
    PdfReader(io.BytesIO(pdf)).pages[0].extract_text(
        visitor_text=lambda text, _cm, place, *_font: heights.update({text.strip().split(":")[0]: place[5]})
    )
    assert heights["Exchange rate"] < heights["Prepayment left after this invoice"] - 8
