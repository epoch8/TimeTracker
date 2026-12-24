"""Pages where an invoice is paid from the client's prepayment: the draft, issuing, cancelling and the issued invoice."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from factories import (
    ApiTokenFactory,
    ExpenseCategoryFactory,
    InvoiceFactory,
    InvoiceItemFactory,
    PrepaymentFactory,
    ProjectFactory,
    RecurringInvoiceFactory,
    TimeEntryFactory,
)

from app import db
from app.models import ExtraGood, Invoice, InvoiceEmail, Permission, Role, Settings
from app.services import InvoiceService
from app.services.currency_service import CurrencyService
from app.services.invoice_time_service import InvoiceTimeService
from app.services.prepayment_service import PrepaymentService
from app.services.recurring_invoice_service import RecurringInvoiceService

pytestmark = [pytest.mark.routes]


@pytest.fixture
def usd_project(test_client, project):
    test_client.currency_code = "USD"
    project.hourly_rate = Decimal("100")
    Settings.get_settings().currency = "USD"  # of an invoice made from hours in one click
    db.session.commit()
    return project


@pytest.fixture
def prepayment(usd_project, test_client):
    row = PrepaymentFactory(client=test_client, amount="4800")
    db.session.commit()
    return row


def _draft(project, user, amount="6000", prepayment=None, currency="USD"):
    invoice = InvoiceFactory(
        project_id=project.id, client_id=project.client_id, created_by=user.id, currency_code=currency, tax_rate=0
    )
    InvoiceItemFactory(invoice_id=invoice.id, unit_price=Decimal(amount))
    invoice.calculate_totals()
    invoice.prepayment_id = prepayment.id if prepayment else None
    db.session.commit()
    return invoice


def _left(prepayment):
    db.session.expire_all()
    return PrepaymentService().balance(prepayment)


def _html(web, url, **options):
    return web.get(url, **options).get_data(as_text=True)


def _events(monkeypatch):
    """What is sent to other programs: the name of the event and the new status in it"""
    news = []
    monkeypatch.setattr(
        "app.utils.invoice_events.emit_event", lambda name, data: news.append((name, data.get("new_status")))
    )
    return news


def _set(web, invoice, status):
    return web.post(f"/invoices/{invoice.id}/status", data={"new_status": status})


def _set_in_bulk(web, invoice, status):
    data = {"invoice_ids[]": [invoice.id], "status": status}
    return web.post("/invoices/bulk-status", data=data, follow_redirects=True)


def _api_headers(invoice):
    _token, plain = ApiTokenFactory.create(user_id=invoice.created_by, scopes="write:invoices")
    db.session.commit()
    return {"Authorization": f"Bearer {plain}"}


def _cancel_by_api(web, invoice, status):
    return web.application.test_client().delete(f"/api/v1/invoices/{invoice.id}", headers=_api_headers(invoice))


def _correct(web, invoice, status):
    return web.post(f"/invoices/{invoice.id}/correct", data={"action": "cancel", "reason": "A mistake"})


@pytest.mark.parametrize(
    "issue, cancel", [(_set, _set), (_set_in_bulk, _set_in_bulk), (_set, _cancel_by_api), (_set, _correct)]
)
def test_issue_and_cancel(admin_authenticated_client, usd_project, user, prepayment, monkeypatch, issue, cancel):
    """The client paid earlier: no receipt, no survey and no event of a payment. The status sent out is the real one"""
    news = _events(monkeypatch)
    monkeypatch.setattr("app.services.payment_service.PaymentService._send_receipt_email", lambda *_a: news.append(1))
    monkeypatch.setattr(
        "app.services.client_survey_service.ClientSurveyService.on_invoice_paid", lambda *_a: news.append(2)
    )
    web = admin_authenticated_client
    first, second = _draft(usd_project, user, "3000", prepayment), _draft(usd_project, user, "6000", prepayment)
    answers = [issue(web, invoice, "sent").get_data(as_text=True) for invoice in (first, second)]
    if issue is _set:
        sent = ("invoice.sent", None)
        assert news == [("invoice.updated", "paid"), sent, ("invoice.updated", "sent"), sent]
        assert "3,000.00 USD is paid from the prepayment" in _html(web, "/invoices")
    else:
        assert (news, "1 invoice was paid from a prepayment, in full or in part" in answers[1]) == ([], True)
    for invoice in (first, second):
        issue(web, invoice, "sent")
    assert (_left(prepayment), first.status, second.outstanding_amount) == (0, "paid", Decimal("4200"))
    page = _html(web, f"/invoices/{_draft(usd_project, user, prepayment=prepayment).id}")
    assert ("The prepayment is used up" in page, "0.00 of 0.00" in page) == (True, False)
    for _again in range(2):
        cancel(web, second, "cancelled")
        assert (_left(prepayment), second.status) == (Decimal("1800"), "cancelled")
    if cancel is _correct:
        assert "1,800.00 USD goes back to the prepayment" in _html(web, "/invoices")


def _step_one(web, project, user):
    today = CurrencyService.today().isoformat()
    data = {
        "client_id": project.client_id,
        "period": "custom",
        "period_start": today,
        "period_end": today,
        "project_ids": [str(project.id)],
        "projects_touched": "1",
        "issue_date": today,
        "due_date": today,
        "currency_code": "USD",
        "client_name": "Client",
    }
    return web.post("/invoices/new", data=data)


def _save_rate(invoice, currency):
    """A draft is put into another currency only at a rate; one to one keeps the numbers readable"""
    day = CurrencyService.today()
    CurrencyService.save_manual_rate(invoice.currency_code, currency, day, Decimal("1"), replace=True, confirmed=True)
    db.session.commit()


def _change_currency(web, invoice, currency="GEL"):
    _save_rate(invoice, currency)
    day = CurrencyService.today().isoformat()
    dates = {"period": "custom", "period_start": day, "period_end": day, "issue_date": day, "due_date": day}
    form = {"client_id": invoice.client_id, "client_name": "Client", "project_ids": [invoice.project_id]}
    return web.post(f"/invoices/{invoice.id}/step-1", data={**form, **dates, "currency_code": currency})


def _put_into_its_currency(web, project, user):
    return _change_currency(web, _draft(project, user, currency="EUR"), "USD")


def _put_into_its_currency_by_api(web, project, user):
    return _change_currency_by_api(web, _draft(project, user, currency="EUR"), "USD")


def _duplicate(web, project, user):
    return web.get(f"/invoices/{_draft(project, user).id}/duplicate")


def _duplicate_with_goods(web, project, user):
    original = _draft(project, user)
    good = ExtraGood(name="Cable", quantity=1, unit_price=Decimal("10"), created_by=user.id, invoice_id=original.id)
    db.session.add(good)
    db.session.commit()
    return web.get(f"/invoices/{original.id}/duplicate")


def _entry(project, user):
    start = datetime.combine(CurrencyService.today(), datetime.min.time())
    entry = TimeEntryFactory(
        user_id=user.id, project_id=project.id, start_time=start, end_time=start + timedelta(hours=1), billable=True
    )
    db.session.commit()
    return entry


def _from_entries(web, project, user):
    return InvoiceService().create_invoice_from_time_entries(project.id, [_entry(project, user).id], user.id)


def _from_service(web, project, user):
    day = CurrencyService.today()
    return InvoiceService().create_invoice(project.id, project.client_id, "Client", day, user.id, currency_code="USD")


def _all_unbilled(web, project, user):
    _entry(project, user)
    return InvoiceService().create_client_unbilled_invoice(project.client_id, user.id)


def _recurring(web, project, user):
    template = RecurringInvoiceFactory(
        project_id=project.id, client_id=project.client_id, created_by=user.id, currency_code="USD"
    )
    RecurringInvoiceService().generate_invoice(template, force=True)
    db.session.commit()


WAYS = [_step_one, _put_into_its_currency, _put_into_its_currency_by_api, _duplicate]
WAYS += [_from_entries, _from_service, _all_unbilled, _recurring]


@pytest.mark.parametrize(
    "make, for_project, chosen",
    [(make, None, "general") for make in WAYS]
    + [(_from_service, "5000", "project"), (_duplicate_with_goods, None, "none")],
)
def test_new_draft_is_to_be_paid_from_the_prepayment(
    admin_authenticated_client, usd_project, user, prepayment, make, for_project, chosen
):
    """The one for its project first, if there is money left. One for another project is not for this invoice

    A prepayment is for work: with goods, expenses or costs on the invoice a person decides.
    """
    another = ProjectFactory(client_id=usd_project.client_id)
    for project, amount in ((another, "9000"), (usd_project, for_project)):
        money = {"amount": amount} if amount else {"receipts": []}
        row = PrepaymentFactory(client=project.client_obj, project=project, **money)
    db.session.commit()
    make(admin_authenticated_client, usd_project, user)
    invoice = Invoice.query.order_by(Invoice.id.desc()).first()
    expected = {"general": prepayment.id, "project": row.id, "none": None}[chosen]
    assert (invoice.status, invoice.currency_code, invoice.prepayment_id) == ("draft", "USD", expected)


def _add_expense(web, invoice):
    day = CurrencyService.today().isoformat()
    data = {"title": "Taxi", "category": "travel", "amount": "104.42", "expense_date": day}
    return web.post(f"/invoices/{invoice.id}/expenses", data=data)


def _add_cost(web, invoice):
    day = CurrencyService.today().isoformat()
    category = ExpenseCategoryFactory(name="Hosting", code="HO1")
    db.session.commit()
    data = {"description": "Server", "category_id": category.id, "amount": "104.42", "cost_date": day}
    return web.post(f"/invoices/{invoice.id}/costs", data=data)


def _add_good(web, invoice):
    return web.post(f"/invoices/{invoice.id}/goods", data={"name": "Cable", "quantity": "1", "unit_price": "104.42"})


def _change_currency_by_api(web, invoice, currency="GEL"):
    _save_rate(invoice, currency)
    api, headers = web.application.test_client(), _api_headers(invoice)
    return api.patch(f"/api/v1/invoices/{invoice.id}", json={"currency_code": currency}, headers=headers)


@pytest.mark.parametrize(
    "change, reason, offer",
    [(add, "A prepayment is for work", " is available") for add in (_add_expense, _add_cost, _add_good)]
    + [(_change_currency, "The invoice is in GEL and the prepayment is in USD", " is available. Choose USD")]
    + [(_change_currency_by_api, "", " is available. Choose USD")],
)
def test_changed_draft_is_not_paid_from_the_prepayment(
    admin_authenticated_client, usd_project, admin_user, prepayment, change, reason, offer
):
    """With other costs a person decides again; in another currency the page says which one to choose"""
    web, invoice = admin_authenticated_client, _draft(usd_project, admin_user, "3000", prepayment)
    page = f"/invoices/{invoice.id}"
    assert "3,000.00 of 4,800.00 USD, 1,800.00 USD will be left" in _html(web, page)
    # The block and the question before issuing follow the lines without a reload; the full page has them too
    line = f"/invoices/{invoice.id}/lines/{invoice.items.first().id}"
    answer = web.post(line, data={"unit_price": "2000"}, headers={"Accept": "application/json"}).get_json()
    for block in (answer["fragments"]["live"], _html(web, page + "?view=full")):
        assert "2,000.00 of 4,800.00 USD, 2,800.00 USD will be left" in block
        assert 'data-on-issue="2,000.00 USD will be paid from the prepayment."' in block
    change(web, invoice)
    html = _html(web, page)
    assert reason in html and "A prepayment of 4,800.00 USD" + offer in html
    _set(web, invoice, "issued")
    assert (_left(prepayment), invoice.status) == (Decimal("4800"), "issued")


def test_draft_with_other_work_than_the_prepayment(admin_authenticated_client, usd_project, user, prepayment):
    prepayment.project = usd_project
    invoice = _draft(usd_project, user)
    other = _entry(ProjectFactory(client_id=usd_project.client_id), user)
    InvoiceTimeService().link_entries(invoice, invoice.items.first(), [other])
    db.session.commit()
    html = _html(admin_authenticated_client, f"/invoices/{invoice.id}")
    assert "The prepayment is for one project, and the invoice bills other work too." in html
    assert ("Before you issue" in html, "Use prepayment" in html) == (True, False)


def test_who_sees_the_money_and_moves_it(
    authenticated_client, usd_project, test_client, user, admin_user, prepayment, monkeypatch
):
    """Who has the permission and may open the client; and the project, when the prepayment is for one"""
    test_client.created_by = admin_user.id  # only the project is open to the person
    web, own = authenticated_client, _draft(usd_project, user, prepayment=prepayment)
    foreign = _draft(usd_project, admin_user, prepayment=prepayment)
    page = _html(web, f"/invoices/{own.id}")
    assert ("Will be paid from the prepayment" in page, "4,800.00" in page) == (True, False)
    for use, chosen in (("0", None), ("1", prepayment.id), ("0", None)):  # the invoice is this person's own
        web.post(f"/invoices/{own.id}/prepayment", data={"use": use})
        assert "4,800.00" not in _html(web, f"/invoices/{own.id}")
        db.session.expire_all()
        assert own.prepayment_id == chosen
    _set(web, own, "issued")
    assert web.post(f"/invoices/{own.id}/prepayment/draw").status_code == 403

    role = Role(name="accountant")
    role.permissions.append(Permission.query.filter_by(name="manage_payments").one())
    user.roles.append(role)
    InvoiceService().transition_status(foreign, "issued")
    db.session.commit()
    assert _left(prepayment) == 0
    for action, data in (("prepayment", {"use": "1"}), ("prepayment/draw", {}), ("prepayment/return", {})):
        web.post(f"/invoices/{foreign.id}/{action}", data=data)
        assert _left(prepayment) == 0  # an invoice of somebody else
    InvoiceService().transition_status(foreign, "cancelled")
    db.session.commit()

    assert "Pay from prepayment" not in _html(web, f"/invoices/{own.id}")
    assert web.post(f"/invoices/{own.id}/prepayment/draw").status_code == 403
    test_client.created_by = user.id
    db.session.commit()
    page = _html(web, f"/invoices/{own.id}")
    assert "Pay from prepayment" in page and "4,800.00 USD available" in page
    news = _events(monkeypatch)
    web.post(f"/invoices/{own.id}/prepayment/draw")
    assert (_left(prepayment), own.outstanding_amount, news) == (0, Decimal("1200"), [("invoice.updated", "issued")])
    page = _html(web, f"/invoices/{own.id}")
    assert "From prepayment" in page and "0.00 USD left after this invoice" in page
    prepayment.project = ProjectFactory(client_id=test_client.id)
    db.session.commit()
    assert web.post(f"/invoices/{own.id}/prepayment/return").status_code == 403
    prepayment.project = None
    db.session.commit()
    assert "Return to prepayment" in _html(web, f"/invoices/{own.id}")
    web.post(f"/invoices/{own.id}/prepayment/return")
    assert (_left(prepayment), own.outstanding_amount, own.status) == (Decimal("4800"), Decimal("6000"), "issued")
    assert "Returned to prepayment" in _html(web, f"/invoices/{own.id}")


def test_recurring_invoice_that_could_not_be_sent(
    admin_authenticated_client, usd_project, admin_user, prepayment, monkeypatch, caplog
):
    """The email fails: the job says so, and the page shows that the client does not have the invoice yet"""
    from app.utils.scheduled_tasks import generate_recurring_invoices

    RecurringInvoiceFactory(
        project_id=usd_project.id,
        client_id=usd_project.client_id,
        client_email="client@example.com",
        created_by=admin_user.id,
        currency_code="USD",
        next_run_date=CurrencyService.today() - timedelta(days=1),
        auto_send=True,
    )
    db.session.commit()

    def fail(invoice, recipient, sender_user=None):
        letter = InvoiceEmail(invoice.id, recipient, "Invoice", sender_user.id, status="failed")
        db.session.add(letter)
        InvoiceService().transition_status(invoice, "issued")
        db.session.commit()
        return False, letter, "The mail server does not answer"

    monkeypatch.setattr("app.utils.email.send_invoice_email", fail)
    with caplog.at_level("INFO"):
        generate_recurring_invoices()
    assert "The mail server does not answer" in caplog.text
    assert "Auto-sent" not in caplog.text and "sent 0 emails" in caplog.text
    assert "Issued, not sent" in _html(admin_authenticated_client, f"/invoices/{Invoice.query.one().id}")
