"""Correct an invoice that is paid from the client's prepayment, and record the extra of a payment as a prepayment."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from factories import InvoiceFactory, InvoiceItemFactory, PrepaymentFactory, ProjectFactory, TimeEntryFactory

from app import db
from app.models import Invoice, InvoiceTimeLink, Payment, Permission, PrepaymentReceipt, Role, Settings
from app.services import InvoiceService, PaymentService
from app.services.credit_note_service import CreditNoteService
from app.services.currency_service import CurrencyService
from app.services.invoice_time_service import InvoiceTimeService
from app.services.prepayment_service import PrepaymentService

pytestmark = [pytest.mark.integration]


@pytest.fixture
def usd_project(test_client, project):
    test_client.currency_code = "USD"
    project.hourly_rate = Decimal("100")
    db.session.commit()
    return project


def _draft(project, user, amount, prepayment=None, currency="USD"):
    invoice = InvoiceFactory(
        project_id=project.id, client_id=project.client_id, created_by=user.id, currency_code=currency, tax_rate=0
    )
    InvoiceItemFactory(invoice_id=invoice.id, unit_price=Decimal(amount))
    invoice.calculate_totals()
    invoice.prepayment_id = prepayment.id if prepayment else None
    db.session.commit()
    return invoice


def _issue(invoice, status="issued"):
    assert InvoiceService().transition_status(invoice, status, force=status == "paid")["success"]
    db.session.commit()
    return invoice


def _left(prepayment):
    db.session.expire_all()
    return PrepaymentService().balance(prepayment)


def _correct(web, invoice, action="reissue"):
    data = {"action": action, "reason": "Two hours too many"}
    return web.post(f"/invoices/{invoice.id}/correct", data=data, follow_redirects=True).get_data(as_text=True)


@pytest.mark.parametrize("action", ["reissue", "cancel"])
def test_invoice_paid_from_the_prepayment_is_corrected(admin_authenticated_client, usd_project, admin_user, action):
    """The money goes back by itself, and the new draft bills the same hours and is paid from the prepayment again"""
    web, prepayment = admin_authenticated_client, PrepaymentFactory(client=usd_project.client_obj)
    _issue(_draft(usd_project, admin_user, "3000", prepayment))
    invoice = _draft(usd_project, admin_user, "4200", prepayment)
    start = datetime(2026, 1, 5, 9)
    entry = TimeEntryFactory(
        user_id=admin_user.id, project_id=usd_project.id, start_time=start, end_time=start + timedelta(hours=2)
    )
    InvoiceTimeService().link_entries(invoice, invoice.items.first(), [entry])
    _issue(invoice)
    assert (invoice.status, _left(prepayment)) == ("paid", Decimal("4800"))
    page = web.get(f"/invoices/{invoice.id}").get_data(as_text=True)
    assert "The new draft will be paid from the prepayment again." in page
    assert page.count("goes back to the prepayment.") == 1 and "return the money first" not in page

    _correct(web, invoice, action)
    assert (_left(prepayment), invoice.status, invoice.amount_paid) == (Decimal("9000"), "cancelled", 0)
    draft = Invoice.query.filter_by(status="draft").one_or_none()
    if action == "cancel":
        assert (draft, entry.paid) == (None, False)
        return
    assert draft.prepayment_id == prepayment.id
    active = InvoiceTimeLink.query.filter_by(time_entry_id=entry.id, released_at=None).one()
    assert (active.invoice_id, active.hours) == (draft.id, Decimal("2"))
    InvoiceItemFactory(invoice_id=draft.id, description="Two hours less", unit_price=Decimal("-120"))
    draft.calculate_totals()
    _issue(draft)
    assert (draft.status, draft.total_amount, _left(prepayment)) == ("paid", Decimal("4080"), Decimal("4920"))


def _client_paid_a_part(project, user, prepayment):
    invoice = _issue(_draft(project, user, "6000", prepayment))
    PaymentService().create_payment(invoice.id, Decimal("1200"), CurrencyService.today(), user.id)
    return invoice


def _marked_as_paid(project, user, prepayment):
    return _issue(_issue(_draft(project, user, "6000", prepayment)), "paid")


def _paid_from_it_later(project, user, prepayment):
    invoice = _issue(_draft(project, user, "3000", prepayment))
    _issue(_draft(project, user, "1000", prepayment))
    return invoice


def _credited(project, user, prepayment):
    invoice = _issue(_draft(project, user, "4000", prepayment))
    CreditNoteService.issue_credit_note(CreditNoteService.create_amount_credit(invoice, user.id, "400"))
    db.session.commit()
    return invoice


@pytest.mark.parametrize(
    "make, left, answer",
    [
        (_client_paid_a_part, "0", "Could not cancel the invoice"),
        (_marked_as_paid, "0", "Could not cancel the invoice"),
        (_paid_from_it_later, "800", "correct the amount on the next one"),
        (_credited, "1200", "has a credit note"),
    ],
)
def test_paid_invoice_that_cannot_be_corrected(admin_authenticated_client, usd_project, admin_user, make, left, answer):
    prepayment = PrepaymentFactory(client=usd_project.client_obj, amount="4800")
    invoice = make(usd_project, admin_user, prepayment)
    count = Invoice.query.count()
    assert (invoice.status, answer in _correct(admin_authenticated_client, invoice)) == ("paid", True)
    assert (_left(prepayment), invoice.status, Invoice.query.count()) == (Decimal(left), "paid", count)


def _pay(web, invoice, amount, extra=True, follow=False, **fields):
    data = {
        "invoice_id": invoice.id,
        "amount": amount,
        "payment_date": CurrencyService.today().isoformat(),
        "status": "completed",
        **({"extra_to_prepayment": "1"} if extra else {}),
        **fields,
    }
    return web.post("/payments/create", data=data, follow_redirects=follow)


def _money():
    """What is recorded: payments of the clients, and money received for prepayments"""
    db.session.expire_all()
    payments = Payment.query.filter(Payment.client_money()).order_by(Payment.id)
    receipts = PrepaymentReceipt.query.order_by(PrepaymentReceipt.id)
    return [row.amount for row in payments], [row.amount for row in receipts]


@pytest.mark.parametrize("before", [None, "general", "general, used up", "project", "project, used up"])
def test_extra_of_a_payment_is_recorded_as_a_prepayment(admin_authenticated_client, usd_project, admin_user, before):
    """The prepayment that fits the invoice gets it, also with nothing left; otherwise a new one for all projects"""
    client, only = usd_project.client_obj, usd_project if before and "project" in before else None
    prepayment = PrepaymentFactory(client=client, amount="500", project=only) if before else None
    if before and "used up" in before:
        _issue(_draft(usd_project, admin_user, "500", prepayment))
    invoice = _issue(_draft(usd_project, admin_user, "1200"))
    page = _pay(admin_authenticated_client, invoice, "1500", payment_date="2026-01-05", follow=True)
    where = usd_project.name if only else "all projects"
    assert f"300.00 USD is recorded as a prepayment for {where}." in page.get_data(as_text=True)

    assert _money() == ([Decimal("1200")], [Decimal("500")] * bool(before) + [Decimal("300")])
    assert (invoice.status, invoice.payment_status) == ("paid", "fully_paid")
    receipt = PrepaymentReceipt.query.order_by(PrepaymentReceipt.id.desc()).first()
    assert (str(receipt.received_on), receipt.reference) == ("2026-01-05", invoice.display_number)
    owner = receipt.prepayment
    assert (owner.client_id, owner.currency_code) == (invoice.client_id, "USD")
    assert owner is prepayment if before else owner.project_id is None


@pytest.mark.parametrize(
    "paid, status, payment, extra",
    [
        ("1200", "completed", "1200", []),
        ("1500", "completed", "1200", [300]),
        ("900", "completed", "900", []),
        ("1500", "pending", "1500", []),  # the money is not here yet
    ],
)
def test_extra_is_what_the_payments_do_not_need(
    admin_authenticated_client, usd_project, admin_user, paid, status, payment, extra
):
    """An amount marked as paid by hand is no money: the payment that comes later is not an extra"""
    prepayment = PrepaymentFactory(client=usd_project.client_obj, amount="4800")
    invoice = _marked_as_paid(usd_project, admin_user, prepayment)
    _pay(admin_authenticated_client, invoice, paid, status=status)
    assert _money() == ([Decimal(payment)], [4800, *extra])
    assert (invoice.payment_status, _left(prepayment)) == ("fully_paid", sum(extra))


@pytest.mark.parametrize("closed", [None, "permission", "module", "client", "project", "project, used up"])
def test_who_may_record_the_extra(authenticated_client, usd_project, test_client, user, admin_user, closed):
    """Who may not move the money of that prepayment saves nothing; without the tick the payment stays whole"""
    if closed != "permission":
        role = Role(name="accountant")
        db.session.add(role)
        role.permissions.append(Permission.query.filter_by(name="manage_payments").one())
        user.roles.append(role)
    if closed == "module":
        Settings.get_settings().disabled_module_ids = ["prepayments"]
    if closed == "client":
        test_client.created_by = admin_user.id
    if closed and "project" in closed:
        prepayment = PrepaymentFactory(client=test_client, project=usd_project)
        if "used up" in closed:
            _issue(_draft(usd_project, admin_user, "12000", prepayment))
        usd_project.created_by = admin_user.id
    db.session.commit()
    invoice = _issue(_draft(usd_project, user, "1200"))
    before = _money()
    page = authenticated_client.get(f"/payments/create?invoice_id={invoice.id}").get_data(as_text=True)
    assert ("extra_to_prepayment" in page) == (closed not in ("permission", "module"))

    response = _pay(authenticated_client, invoice, "1500")
    if closed:
        assert response.status_code == 403
        assert "You may not record a prepayment for this invoice" in response.get_data(as_text=True)
        assert (_money(), invoice.status) == (before, "issued")
        _pay(authenticated_client, invoice, "1500", extra=False)
        assert (_money(), invoice.payment_status) == (([Decimal("1500")], before[1]), "overpaid")
    else:
        assert _money() == ([Decimal("1200")], [Decimal("300")])


@pytest.mark.parametrize(
    "case, answer",
    [
        ("other currency", "Enter only 1,200.00 EUR here"),
        ("prepaid hours", "prepaid hours every month"),
        ("prepayment of another project", "another prepayment in USD"),
        ("nothing owed", "This invoice is already paid"),
        ("recorded before", "The extra 300.00 USD is already recorded as a prepayment"),
        ("future", "not in the future"),
    ],
)
def test_extra_that_cannot_be_recorded(admin_authenticated_client, usd_project, admin_user, case, answer):
    """Nothing is saved then, not even the part that the invoice needs"""
    fields = {}
    if case == "prepaid hours":
        usd_project.client_obj.prepaid_hours_monthly = Decimal("10")
    if case == "prepayment of another project":
        client = usd_project.client_obj
        PrepaymentFactory(client=client, amount="100", project=ProjectFactory(client_id=client.id))
    if case == "future":
        fields["payment_date"] = (CurrencyService.today() + timedelta(days=2)).isoformat()
    invoice = _issue(_draft(usd_project, admin_user, "1200", currency="EUR" if case == "other currency" else "USD"))
    if case == "nothing owed":
        PaymentService().create_payment(invoice.id, Decimal("1200"), CurrencyService.today(), admin_user.id)
    if case == "recorded before":  # the payment was deleted to correct it, its extra stayed
        _pay(admin_authenticated_client, invoice, "1500")
        PaymentService().delete_payment(Payment.query.one().id, admin_user.id)
    before = _money(), invoice.status

    response = _pay(admin_authenticated_client, invoice, "1500", **fields)
    page = response.get_data(as_text=True)
    assert (response.status_code, answer in page) == (409, True)
    assert case != "recorded before" or "record the rest" not in page
    assert (_money(), invoice.status) == before
