"""An invoice is paid from the client's prepayment when it is issued, and gives the money back when it is cancelled.

Never more is taken than is left or owed, never twice, and never the money of another client.
"""

from decimal import Decimal

import pytest
from factories import (
    ClientFactory,
    InvoiceFactory,
    InvoiceItemFactory,
    PrepaymentFactory,
    ProjectFactory,
    TimeEntryFactory,
    UserFactory,
)

from app import db
from app.models import Payment, Settings
from app.services import InvoiceService, PaymentService
from app.services.credit_note_service import CreditNoteService
from app.services.currency_service import CurrencyService
from app.services.invoice_approval_service import InvoiceApprovalService
from app.services.invoice_correction_service import InvoiceCorrectionService
from app.services.invoice_prepayment_service import InvoicePrepaymentService
from app.services.invoice_time_service import InvoiceTimeService
from app.services.prepayment_service import PrepaymentService, ReceiptData

pytestmark = [pytest.mark.integration]


@pytest.fixture
def usd_client(app):
    return ClientFactory(currency_code="USD")


def _data(amount):
    return ReceiptData(received_on=CurrencyService.today(), amount=amount)


def _draft(client, amount, user, prepayment=None, currency="USD", project=None):
    """A draft with one line, to be paid from the prepayment"""
    project = project or ProjectFactory(client_id=client.id)
    invoice = InvoiceFactory(
        client_id=client.id, project_id=project.id, created_by=user.id, currency_code=currency, tax_rate=Decimal("0")
    )
    InvoiceItemFactory(invoice_id=invoice.id, quantity=Decimal("1"), unit_price=Decimal(amount))
    invoice.calculate_totals()
    invoice.prepayment_id = prepayment.id if prepayment else None
    db.session.commit()
    return invoice


def _set_status(invoice, status, **options):
    result = InvoiceService().transition_status(invoice, status, **options)
    db.session.commit()
    return result


def _issued(*args, **options):
    invoice = _draft(*args, **options)
    assert _set_status(invoice, "issued")["success"]
    return invoice


def _pay(invoice, amount, user):
    assert PaymentService().create_payment(invoice.id, Decimal(amount), CurrencyService.today(), user.id)["success"]


def _left(prepayment):
    return PrepaymentService().balance(prepayment)


def _draws(invoice):
    query = Payment.query.filter_by(invoice_id=invoice.id, status="completed").filter(~Payment.client_money())
    return [payment.amount for payment in query.order_by(Payment.id)]


@pytest.mark.parametrize(
    "received, amount, client_paid, drawn, due, left, status",
    [
        ("12000", "3000", None, "3000", "0", "9000", "paid"),
        ("4800", "6000", None, "4800", "1200", "0", "issued"),
        ("12000", "3000", "1000", "2000", "0", "10000", "paid"),
        ("12000", "0", None, None, "0", "12000", "issued"),
    ],
    ids=["in full", "in part", "after the client's own payment", "nothing to pay"],
)
def test_issuing_pays_the_invoice(usd_client, user, received, amount, client_paid, drawn, due, left, status):
    prepayment = PrepaymentFactory(client=usd_client, amount=received)
    invoice = _draft(usd_client, amount, user, prepayment)
    if client_paid:
        _pay(invoice, client_paid, user)

    result = _set_status(invoice, "issued")
    assert (result["status"], result["final_status"], result["prepayment_drawn"]) == (
        "issued",
        status,
        Decimal(drawn or 0),
    )
    assert (invoice.status, invoice.outstanding_amount, _left(prepayment)) == (status, Decimal(due), Decimal(left))
    at_issue = invoice.prepayment_drawn, invoice.prepayment_amount_due, invoice.prepayment_balance_after
    assert at_issue == ((Decimal(drawn), Decimal(due), Decimal(left)) if drawn else (None, None, None))
    # Without anybody signed in, as from a job: the person who made the invoice
    assert {row.received_by for row in Payment.query} <= {user.id}

    _set_status(invoice, "sent")  # sent later, or the same request once more: nothing more is taken
    _set_status(invoice, "issued")
    assert (len(_draws(invoice)), _left(prepayment)) == (1 if drawn else 0, Decimal(left))


def test_new_tax_is_saved_together_with_the_total(usd_client, user):
    """An invoice issued right after the change takes the new total, so it is not paid while money is owed"""
    prepayment = PrepaymentFactory(client=usd_client, amount="12000")
    invoice = _draft(usd_client, "1000", user, prepayment)
    assert InvoiceService().update_invoice(invoice.id, user.id, tax_rate=20)["success"]
    _set_status(invoice, "issued")
    assert (invoice.status, invoice.total_amount, _left(prepayment)) == ("paid", Decimal("1200"), Decimal("10800"))


@pytest.mark.parametrize("ticked", [True, False])
def test_rest_is_paid_when_more_money_comes(usd_client, user, ticked):
    prepayment = PrepaymentFactory(client=usd_client, amount="4800")
    invoice = _issued(usd_client, "6000", user, prepayment if ticked else None)
    service = InvoicePrepaymentService()
    _pay(invoice, "1200", user)  # by mistake: deleted again, it leaves what came from the prepayment
    PaymentService().delete_payment(Payment.query.filter(Payment.client_money()).one().id, user.id)
    assert invoice.outstanding_amount == (Decimal("1200") if ticked else Decimal("6000"))
    PrepaymentService().add(prepayment, "receipt", _data("10000"), None)
    _set_status(invoice, "sent")  # new money is taken only when somebody asks for it
    assert _left(prepayment) == (Decimal("10000") if ticked else Decimal("14800"))

    result = service.pay(invoice, user.id)
    assert (result["success"], invoice.status, _left(prepayment)) == (True, "paid", Decimal("8800"))
    assert _draws(invoice) == ([Decimal("4800"), Decimal("1200")] if ticked else [Decimal("6000")])
    # The document that the client has says what was taken when the invoice was issued
    assert invoice.prepayment_amount_due == (Decimal("1200") if ticked else 0)
    assert (service.pay(invoice, user.id)["success"], _left(prepayment)) == (False, Decimal("8800"))


def _credit_after_the_client_paid_the_rest(invoice, user):
    _pay(invoice, "1200", user)
    CreditNoteService.create_full_credit(invoice, user.id)


CANCEL = {
    "status": lambda invoice, user: _set_status(invoice, "cancelled"),
    "correct": lambda invoice, user: InvoiceCorrectionService().cancel(invoice, "A mistake", user.id),
    "reissue": lambda invoice, user: InvoiceCorrectionService().reissue(invoice, "A mistake", user.id),
    "full credit note": lambda invoice, user: CreditNoteService.create_full_credit(invoice, user.id),
    "credit note, partly paid by the client": _credit_after_the_client_paid_the_rest,
    "return": lambda invoice, user: InvoicePrepaymentService().give_back(invoice, user.id),
}


@pytest.mark.parametrize("way, module_on", [(way, True) for way in CANCEL] + [("status", False)])
def test_money_comes_back_once(usd_client, user, way, module_on):
    """It comes back with the module switched off too; nothing is taken then"""
    prepayment = PrepaymentFactory(client=usd_client, amount="4800")
    invoice = _issued(usd_client, "6000", user, prepayment)
    if not module_on:
        Settings.get_settings().disabled_module_ids = ["prepayments"]
    result = CANCEL[way](invoice, user)
    db.session.commit()
    own_money = 1200 if way == "credit note, partly paid by the client" else 0
    assert (_left(prepayment), invoice.amount_paid) == (Decimal("4800"), own_money)

    if way == "reissue":  # the new draft is paid from it again when it is issued
        assert (result.prepayment_id, result.prepayment_drawn) == (prepayment.id, None)
    if way == "return":  # the invoice is still owed, and its PDF has to say so
        assert (invoice.status, invoice.prepayment_amount_due) == ("issued", None)
        assert CANCEL[way](invoice, user)["success"] is False
    else:
        assert (invoice.status, invoice.prepayment_drawn) == ("cancelled", Decimal("4800"))
        _set_status(invoice, "cancelled", force=True)
    if not module_on:
        other = _draft(usd_client, "3000", user, prepayment, currency="EUR")  # chosen before, and nobody checks it
        InvoiceService().issue_before_sending(other)
        assert other.status == "draft"  # as without a prepayment: it is issued when the email is sent
        assert _set_status(other, "issued")["success"]
        assert InvoicePrepaymentService().pay(invoice, user.id)["success"] is False
    assert _left(prepayment) == Decimal("4800")


@pytest.mark.parametrize(
    "received, client_paid, credit, back, status",
    [
        ("4800", "1200", "120", "120", "paid"),
        ("4800", None, "1200", "0", "paid"),
        ("4800", None, "2000", "800", "paid"),
        ("4800", None, "100", "0", "issued"),
        ("12000", None, "120", "120", "paid"),
    ],
)
def test_credit_note_returns_what_is_paid_too_much(usd_client, user, received, client_paid, credit, back, status):
    prepayment = PrepaymentFactory(client=usd_client, amount=received)
    invoice = _issued(usd_client, "6000", user, prepayment)
    if client_paid:
        _pay(invoice, client_paid, user)
    left, at_issue = _left(prepayment), invoice.prepayment_drawn
    PrepaymentService().add(prepayment, "receipt", _data("10000"), None)  # new money is not taken by a credit note

    note = CreditNoteService.create_amount_credit(invoice, user.id, credit)
    assert _left(prepayment) == left + 10000  # a draft of a note changes nothing
    for _again in range(2):
        CreditNoteService.issue_credit_note(note, user.id)
        db.session.commit()
        assert _left(prepayment) == left + 10000 + Decimal(back)
        assert (invoice.status, invoice.outstanding_amount >= 0, invoice.prepayment_drawn) == (status, True, at_issue)


def _foreign(client, user):
    return _draft(ClientFactory(), "1000", user)


def _other_currency(client, user):
    return _draft(client, "1000", user, currency="EUR")


def _other_project(client, user):
    return _draft(client, "1000", user)


def _hours_of(project_id=None, client_id=None):
    def draft(client, user):
        own = PrepaymentService().prepayments.of_client(client.id)[0].project
        invoice = _draft(client, "1000", user, project=own)
        target = {"project_id": project_id and ProjectFactory(client_id=client.id).id}
        entry = TimeEntryFactory(user_id=user.id, client_id=client.id if client_id else None, **target)
        InvoiceTimeService().link_entries(invoice, invoice.items.first(), [entry])
        return invoice

    return draft


@pytest.mark.parametrize(
    "for_project, make",
    [
        (False, _foreign),
        (False, _other_currency),
        (True, _other_project),
        (True, _hours_of(project_id=True)),
        (True, _hours_of(client_id=True)),
    ],
    ids=["client", "currency", "project", "hours of another project", "hours without a project"],
)
def test_invoice_that_the_prepayment_is_not_for_is_not_issued(usd_client, user, admin_user, for_project, make):
    project = ProjectFactory(client_id=usd_client.id) if for_project else None
    prepayment = PrepaymentFactory(client=usd_client, project=project)
    invoice = make(usd_client, user)
    invoice.prepayment_id = prepayment.id  # the draft was changed after it was chosen
    db.session.commit()
    result = _set_status(invoice, "issued")
    assert (result["success"], result["error"]) == (False, "prepayment_not_applicable")
    assert (invoice.status, _draws(invoice), _left(prepayment)) == ("draft", [], Decimal("12000"))

    # The approval stays open, and says why
    approvals = InvoiceApprovalService()
    approval = approvals.request_approval(invoice.id, user.id, [admin_user.id])["approval"]
    answer = approvals.approve(approval.id, admin_user.id)
    assert (answer["success"], answer["message"]) == (False, result["message"])
    assert (approval.status, approval.stages[0]["status"], invoice.status) == ("pending", "pending", "draft")

    invoice.prepayment_id = None
    assert _set_status(invoice, "issued")["success"]
    assert InvoicePrepaymentService().pay(invoice, user.id)["success"] is False


def test_only_the_latest_paid_invoice_gives_the_money_back(usd_client, user):
    """The later invoice says how much was left. A full credit note is a document of its own, so it is allowed"""
    prepayment = PrepaymentFactory(client=usd_client)
    first = _issued(usd_client, "13000", user, prepayment)
    PrepaymentService().add(prepayment, "receipt", _data("5000"), None)
    second = _issued(usd_client, "4200", user, prepayment)
    service = InvoicePrepaymentService()
    assert service.pay(first, user.id)["success"]  # the last 800 do not make it the latest one
    assert _left(prepayment) == 0

    refused = _set_status(first, "cancelled", actor_id=user.id)
    assert (refused["success"], refused["error"]) == (False, "later_prepayment_draws")
    assert refused["message"].startswith(f"Invoice {second.invoice_number} is paid from the same prepayment")
    second.created_by = UserFactory().id  # an invoice that is not open to the person is not named
    assert _set_status(first, "cancelled", actor_id=user.id)["message"].startswith("Another invoice is paid")
    assert (service.give_back(first, user.id)["success"], first.status, _left(prepayment)) == (False, "issued", 0)

    CreditNoteService.create_full_credit(first, user.id)
    assert _left(prepayment) == Decimal("12800")
    assert (service.give_back(second, user.id)["success"], _left(prepayment)) == (True, Decimal("17000"))


@pytest.mark.parametrize(
    "opens, for_project, chosen",
    [
        ("nothing", False, False),
        ("project", False, True),
        ("project of another client", False, False),
        ("client", True, False),
    ],
)
def test_prepayment_is_chosen_for_who_may_open_the_client(usd_client, user, opens, for_project, chosen):
    """Or the project of the invoice: by hand, for a new draft, and by who issues it when somebody else chose it

    A prepayment for one project needs that project.
    """
    usd_client.created_by = user.id if opens == "client" else None
    owner = ClientFactory() if "another" in opens else usd_client
    project = ProjectFactory(client_id=owner.id, created_by=user.id if "project" in opens else None)
    prepayment = PrepaymentFactory(client=usd_client, project=project if for_project else None)
    invoice = _draft(usd_client, "1000", user, project=project)
    service = InvoicePrepaymentService()
    assert (service.draft_info(invoice, user) is not None) is chosen
    assert service.choose(invoice, True, user)["success"] is chosen
    invoice.prepayment_id = None
    service.choose_for_new_draft(invoice)
    assert invoice.prepayment_id == (prepayment.id if chosen else None)
    invoice.prepayment_id = prepayment.id
    result = _set_status(invoice, "issued", actor_id=user.id)
    assert (result["success"], len(_draws(invoice))) == (chosen, int(chosen))
    assert chosen or "You have no access to this prepayment" in result["message"]


@pytest.mark.parametrize(
    "received, billed, is_open, told",
    [("500", True, True, True), ("500", True, False, False), ("500", False, True, False), (None, True, True, False)],
    ids=["told", "project is not open", "invoice without the project", "no money left"],
)
def test_draft_says_why_a_prepayment_for_one_project_is_not_used(usd_client, user, received, billed, is_open, told):
    project = ProjectFactory(client_id=usd_client.id, created_by=user.id if is_open else None)
    prepayment = PrepaymentFactory(client=usd_client, project=project, amount=received or "1")
    if not received:
        PrepaymentService().add(prepayment, "refund", _data("1"), None)
    invoice = _draft(usd_client, "1000", user)  # for another project
    if billed:
        entry = TimeEntryFactory(user_id=user.id, project_id=project.id, client_id=None)
        InvoiceTimeService().link_entries(invoice, invoice.items.first(), [entry])
    info = InvoicePrepaymentService().draft_info(invoice, user)
    assert (info is not None) is told
    if told:  # without amounts: the person may not see them
        assert (info.other_work, info.chosen, info.on_issue, info.left) == (True, False, "", None)
        assert info.refusal == "The prepayment is for one project, and the invoice bills other work too."
