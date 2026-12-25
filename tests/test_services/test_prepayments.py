"""Money that a client pays in advance: what is recorded, what is left, and what is refused.

What is left = received - returned to the client - paid for invoices. It never goes below zero.
"""

from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from factories import (
    ApiTokenFactory,
    ClientFactory,
    InvoiceFactory,
    InvoiceItemFactory,
    PaymentFactory,
    PrepaymentFactory,
    ProjectFactory,
    TimeEntryFactory,
)

from app import db
from app.models import (
    AuditLog,
    BillingEntity,
    ClientEntity,
    ExchangeRate,
    Payment,
    Prepayment,
    PrepaymentReceipt,
    RateOverride,
    TimeEntry,
)
from app.services import ProjectService
from app.services.currency_service import CurrencyService
from app.services.invoice_time_service import InvoiceTimeService
from app.services.prepayment_service import PrepaymentService, ReceiptData, Target

pytestmark = [pytest.mark.integration]


@pytest.fixture
def service(app):
    return PrepaymentService()


@pytest.fixture
def usd_client(app):
    return ClientFactory(currency_code="USD")


def _data(amount="12000", **values):
    return ReceiptData(**{"received_on": CurrencyService.today(), "amount": amount, **values})


def _prepayment(client, amount="12000", project=None, currency="USD", **values):
    """A saved prepayment with its first receipt"""
    result = PrepaymentService().create(client, Target(currency, project), _data(amount, **values), None)
    assert result["success"], result
    db.session.commit()
    return result["prepayment"]


def _paid_invoice(prepayment, amount, user, status="completed"):
    """An invoice of the user, paid from the prepayment"""
    invoice = InvoiceFactory(
        client_id=prepayment.client_id, created_by=user.id, currency_code="USD", total_amount=amount, subtotal=amount
    )
    invoice.status, invoice.amount_paid, invoice.payment_status = "paid", Decimal(amount), "fully_paid"
    payment = PaymentFactory(
        invoice_id=invoice.id, amount=Decimal(amount), currency="USD", status=status, prepayment_id=prepayment.id
    )
    db.session.commit()
    return payment


def test_what_is_left(service, usd_client, user):
    prepayment = _prepayment(usd_client, "7000.10")
    assert service.add(prepayment, "receipt", _data("5000.20", reference="second"), user.id)["success"]
    assert service.add(prepayment, "refund", _data("1000"), user.id)["success"]
    _paid_invoice(prepayment, "3000", user)
    _paid_invoice(prepayment, "500", user, status="refunded")  # given back to the prepayment
    assert service.balance(prepayment) == Decimal("8000.30")


@pytest.mark.parametrize(
    "original, rate, base, amount, stored, text",
    [
        ("25857 GEL", "2.5857", "USD", "10000.00", "0.38674247", "1 USD = 2.5857 GEL"),
        ("1000 EUR", "1.07081255", "EUR", "1070.81", "1.07081255", "1 EUR = 1.07081255 USD"),
    ],
)
def test_money_in_another_currency(service, usd_client, original, rate, base, amount, stored, text):
    original, currency = original.split()
    prepayment = _prepayment(
        usd_client, amount, original_amount=original, original_currency=currency, rate=rate, rate_base=base
    )
    receipt = prepayment.receipts[0]
    recorded = (Decimal(amount), Decimal(stored), text)
    assert (receipt.amount, receipt.exchange_rate, receipt.exchange_rate_text) == recorded
    assert ExchangeRate.query.count() == 0  # the rate of the client's bank is not a rate for everybody

    saved = ReceiptData.of(receipt)
    assert service.edit(prepayment, receipt.id, saved._replace(reference="INV 7"))["success"]
    assert (receipt.amount, receipt.exchange_rate, receipt.exchange_rate_text) == recorded

    # Twice as much came: the amount has to follow, not the rate
    changed = saved._replace(original_amount=str(2 * int(original)))
    assert service.edit(prepayment, receipt.id, changed)["field"] == "amount"
    asked = service.edit(prepayment, receipt.id, changed._replace(amount=""))
    assert (asked["error"], receipt.amount) == ("check_rate", Decimal(amount))
    assert service.edit(prepayment, receipt.id, asked["data"])["success"]
    assert abs(receipt.amount - 2 * Decimal(amount)) <= Decimal("0.01")
    assert receipt.exchange_rate_text == text


@pytest.mark.parametrize(
    "original, amount, rate, shown",
    [
        ("25857 GEL", "", "", ("10000.00", "2.5857", "USD")),  # the rate of the day
        ("25857 GEL", "", "2.5857 GEL", ("66858.44", "2.5857", "GEL")),  # typed the wrong way round
        ("25857 GEL", "10000", "", ("10000.00", "2.5857", "USD")),
        ("25857 GEL", "25857", "", ("25857.00", "1", "GEL")),  # the same number typed twice
        ("30000001.01 EUR", "32124377.70", "", ("32124377.70", "1.07081255", "EUR")),
        ("25857 GEL", "9576.67", "2.7 USD", ("10000.00", "2.5857", "USD")),  # filled in before the date was changed
    ],
)
def test_calculated_value_is_shown_before_it_is_saved(service, usd_client, original, amount, rate, shown):
    CurrencyService.save_manual_rate("USD", "GEL", CurrencyService.today(), "2.5857")
    original, currency = original.split()
    number, _space, base = rate.partition(" ")
    given = _data(amount, original_amount=original, original_currency=currency, rate=number, rate_base=base)
    given = given._replace(day_rate="2026-12-01 GEL 2.7 9576.67")
    asked = service.create(usd_client, Target("USD", None), given, None)
    data = asked["data"]
    assert (asked["error"], (data.amount, data.rate, data.rate_base)) == ("check_rate", shown)
    assert Prepayment.query.count() == 0

    prepayment = service.create(usd_client, Target("USD", None), data, None)["prepayment"]
    receipt = prepayment.receipts[0]
    assert service.edit(prepayment, receipt.id, ReceiptData.of(receipt))["success"]
    assert receipt.amount == Decimal(shown[0])


@pytest.mark.parametrize(
    "values, field",
    [
        ({"amount": "0.001"}, "amount"),
        ({"amount": "-5"}, "amount"),
        ({"amount": "NaN"}, "amount"),
        ({"amount": "1e400"}, "amount"),
        ({"amount": "10000000000"}, "amount"),
        ({"amount": ""}, "amount"),
        ({"received_on": None}, "received_on"),
        ({"received_on": CurrencyService.today() + timedelta(days=2)}, "received_on"),
        ({"client_entity_id": "of another client"}, None),
        ({"original_amount": "25857"}, "original_currency"),
        ({"original_amount": "0", "original_currency": "GEL"}, "original_amount"),
        ({"original_amount": "25857", "original_currency": "GEL", "rate": "0", "rate_base": "USD"}, "rate"),
        ({"original_amount": "25857", "original_currency": "GEL", "rate": "2.5857"}, "rate_base"),
        # At this rate it is 66,858.44 and not 12,000
        ({"original_amount": "25857", "original_currency": "GEL", "rate": "2.5857", "rate_base": "GEL"}, "amount"),
        ({"amount": "", "original_amount": "25857", "original_currency": "GEL"}, "rate"),  # no rate is known
    ],
)
def test_refused_values(service, usd_client, values, field):
    if "client_entity_id" in values:
        stranger = ClientEntity(client_id=ClientFactory().id, legal_name="Another Ltd")
        db.session.add(stranger)
        db.session.flush()
        values = {"client_entity_id": stranger.id}
    result = service.create(usd_client, Target("USD", None), _data(**values), None)
    assert (result["success"], result["field"]) == (False, field)
    assert Prepayment.query.count() == 0


@pytest.mark.parametrize(
    "values, left",
    [
        ({"amount": "2000"}, "1800.00"),
        ({"amount": "1800"}, "0.00"),
        (
            {
                "amount": "1800",
                "original_amount": "4860",
                "original_currency": "GEL",
                "rate": "2.7",
                "rate_base": "USD",
            },
            "0.00",
        ),
    ],
)
def test_refund_only_of_what_is_left(service, usd_client, user, values, left):
    prepayment = _prepayment(usd_client, "1800")
    result = service.add(prepayment, "refund", _data(**values), user.id)
    assert result["success"] is (left == "0.00")
    assert service.balance(prepayment) == Decimal(left)
    assert result["success"] or "1,800.00 USD" in result["message"]


def test_money_spent_or_returned_cannot_be_corrected_away(service, usd_client, user):
    prepayment = _prepayment(usd_client, "12000")
    receipt = prepayment.receipts[0]
    _paid_invoice(prepayment, "10200", user)
    assert service.edit(prepayment, receipt.id, _data("10000"))["error"] == "below_zero"
    assert service.delete(prepayment, receipt.id)["error"] == "below_zero"
    assert service.edit(prepayment, receipt.id, _data("11000"))["success"]
    service.add(prepayment, "refund", _data("500"), user.id)
    refund = next(row for row in prepayment.receipts if row.is_refund)
    assert service.edit(prepayment, refund.id, _data("900"))["error"] == "below_zero"
    assert service.edit(prepayment, refund.id, _data("800"))["success"]
    assert service.balance(prepayment) == 0
    assert service.delete(prepayment, refund.id)["success"]
    assert service.balance(prepayment) == 800


@pytest.mark.parametrize(
    "client_currency, project_currency, targets",
    [
        (None, None, []),
        (None, "EUR", ["EUR project"]),
        ("USD", None, ["USD", "USD project"]),
        ("USD", "EUR", ["EUR", "USD", "EUR project"]),
    ],
)
def test_currencies_to_choose_from(service, admin_user, client_currency, project_currency, targets):
    """Only those that the client is billed in, so that the money can pay an invoice"""
    client = ClientFactory(currency_code=client_currency)
    ProjectFactory(client_id=client.id, currency_code=project_currency)
    ProjectFactory(client_id=client.id, currency_code="GBP", status="archived")
    found = service.targets(client, admin_user)
    assert [f"{target.currency}{' project' if target.project else ''}" for target in found] == targets


@pytest.mark.parametrize(
    "first, second", [(False, False), (False, True), (True, False)], ids=["same", "project", "all"]
)
def test_second_prepayment(service, usd_client, user, first, second):
    """The same one is added to. One for a project and one for all projects do not hold money side by side"""
    project = ProjectFactory(client_id=usd_client.id)
    prepayment = _prepayment(usd_client, "100", project if first else None)
    target = Target("USD", project if second else None)
    assert service.create(usd_client, target, _data(), user.id)["success"] is False
    service.add(prepayment, "refund", _data("100"), user.id)
    assert service.create(usd_client, target, _data(), user.id)["success"] is (first != second)
    # The first one is empty now: it gets no more money next to the second one
    assert service.add(prepayment, "receipt", _data("50"), user.id)["success"] is (first == second)


def test_only_what_can_be_saved_is_offered(service, usd_client, admin_user):
    project, other = (ProjectFactory(client_id=usd_client.id) for _number in range(2))

    def offered():
        card = service.overview(usd_client, admin_user)
        return card["targets"], card["blocked"], [item["can_add"] for item in card["prepayments"]]

    whole = _prepayment(usd_client, "100")
    assert offered() == ([], True, [True])
    service.add(whole, "refund", _data("100"), admin_user.id)
    _prepayment(usd_client, "100", project)
    assert offered() == ([Target("USD", other)], False, [False, True])
    usd_client.prepaid_hours_monthly = 40
    assert offered() == ([], True, [False, False])


def test_deleting_the_last_receipt(service, usd_client, user):
    """Entered by mistake: nothing is left of it. With an invoice once paid from it the history stays"""
    prepayment = _prepayment(usd_client)
    draft = InvoiceFactory(client_id=usd_client.id, created_by=user.id)
    draft.prepayment_id = prepayment.id
    assert service.delete(prepayment, prepayment.receipts[0].id)["success"]
    db.session.commit()
    assert draft.prepayment_id is None  # not chosen any more: SQLite gives its number to the next prepayment
    assert Prepayment.query.count() == PrepaymentReceipt.query.count() == 0
    log = AuditLog.query.filter_by(entity_type="PrepaymentReceipt", action="deleted").one()
    assert "receipt 12000.00" in log.entity_name

    prepayment = _prepayment(usd_client)
    _paid_invoice(prepayment, "500", user, status="refunded")
    assert service.delete(prepayment, prepayment.receipts[0].id)["success"]
    assert (Prepayment.query.count(), service.balance(prepayment)) == (1, 0)


def test_archived_client_can_only_get_money_back(service, usd_client, admin_user):
    ProjectFactory(client_id=usd_client.id)
    prepayment = _prepayment(usd_client, "1800")
    usd_client.archive()
    assert service.targets(usd_client, admin_user) == []
    assert service.add(prepayment, "refund", _data("1800"), admin_user.id)["success"]


def test_prepaid_hours_and_prepayment_exclude_each_other(service, usd_client, user, admin_authenticated_client):
    usd_client.prepaid_hours_monthly = 40
    assert service.create(usd_client, Target("USD", None), _data(), user.id)["error"] == "prepaid_hours"
    usd_client.prepaid_hours_monthly = None
    prepayment = _prepayment(usd_client)
    form = {"name": usd_client.name, "currency_code": "USD", "prepaid_hours_monthly": "40", "billable": "on"}
    admin_authenticated_client.post(f"/clients/{usd_client.id}/edit", data=form)
    db.session.refresh(usd_client)
    assert usd_client.prepaid_hours_monthly is None

    # With nothing left the hours are accepted, and then no more money is
    service.add(prepayment, "refund", _data(), user.id)
    admin_authenticated_client.post(f"/clients/{usd_client.id}/edit", data=form)
    db.session.refresh(usd_client)
    assert usd_client.prepaid_hours_monthly == 40
    assert service.add(prepayment, "receipt", _data("5000"), user.id)["error"] == "prepaid_hours"


@pytest.mark.parametrize("url", ["/{0}s/{1}/delete", "/{0}s/bulk-delete"])
@pytest.mark.parametrize("kind", ["client", "project"])
def test_client_and_project_with_a_prepayment_are_not_deleted(usd_client, admin_authenticated_client, kind, url):
    project = ProjectFactory(client_id=usd_client.id) if kind == "project" else None
    _prepayment(usd_client, project=project)
    row = project or usd_client
    page = admin_authenticated_client.post(
        url.format(kind, row.id), data={f"{kind}_ids[]": row.id}, follow_redirects=True
    )
    assert "prepayment" in page.get_data(as_text=True)
    assert db.session.get(type(row), row.id) is not None


def test_legal_entity_of_a_receipt_is_in_use(usd_client):
    payer = ClientEntity(client_id=usd_client.id, legal_name="Example Ltd")
    receiver = BillingEntity(short_name="Example", legal_name="Example LLC")
    db.session.add_all([payer, receiver])
    db.session.flush()
    assert not payer.is_used() and not receiver.is_used()
    _prepayment(usd_client, client_entity_id=payer.id, billing_entity_id=receiver.id)
    assert payer.is_used() and receiver.is_used()


def test_project_with_a_prepayment_keeps_its_client_and_currency(usd_client, user):
    project = ProjectFactory(client_id=usd_client.id)
    _prepayment(usd_client, project=project)
    other = ClientFactory(currency_code="USD")
    service = ProjectService()
    assert service.update_project(project.id, user.id, client_id=other.id)["error"] == "project_has_prepayment"
    assert project.client_id == usd_client.id
    assert service.update_project(project.id, user.id, currency_code="EUR")["error"] == "currency_change_blocked"
    assert service.currency_service.client_change_error(usd_client, "EUR")["error"] == "currency_change_blocked"
    assert service.update_project(project.id, user.id, name="New name")["success"]


@pytest.mark.parametrize(
    "act",
    [
        lambda web, api, id: web.post(f"/payments/{id}/edit", data={"amount": "1", "payment_date": "2026-01-01"}),
        lambda web, api, id: web.post(f"/payments/{id}/delete"),
        lambda web, api, id: web.post(f"/payments/{id}/refund"),
        lambda web, api, id: web.post("/payments/bulk-delete", data={"payment_ids[]": id}),
        lambda web, api, id: web.post("/payments/bulk-status", data={"payment_ids[]": id, "status": "refunded"}),
        lambda web, api, id: api.put(f"/api/v1/payments/{id}", json={"amount": 1}),
        lambda web, api, id: api.delete(f"/api/v1/payments/{id}"),
    ],
    ids=["edit", "delete", "refund", "bulk delete", "bulk status", "api edit", "api delete"],
)
def test_payment_from_a_prepayment_is_not_changed_by_hand(app, usd_client, admin_user, admin_authenticated_client, act):
    payment = _paid_invoice(_prepayment(usd_client), "3000", admin_user)
    _token, plain = ApiTokenFactory.create(admin_user.id, scopes="write:payments")
    db.session.commit()
    api = app.test_client()
    api.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {plain}"

    response = act(admin_authenticated_client, api, payment.id)
    assert response.status_code == (409 if response.is_json else 302)
    db.session.expire_all()
    payment = db.session.get(Payment, payment.id)
    assert (payment.amount, payment.status, payment.invoice.amount_paid) == (3000, "completed", 3000)


def test_our_balance_takes_off_unbilled_work(service, usd_client, user, admin_user):
    """9,000 left. Not billed: 50 h at 60, 30 h at a personal 40, 2 h at 10 elsewhere, 2 h at the client's 80: 4,620"""
    project = ProjectFactory(client_id=usd_client.id, hourly_rate=Decimal("60"))
    db.session.add(RateOverride(project_id=project.id, user_id=user.id, hourly_rate=Decimal("40")))
    prepayment = _prepayment(usd_client, "9000")
    start = datetime.combine(CurrencyService.today() - timedelta(days=9), time())
    for person, hours in ((admin_user, 50), (user, 30)):
        TimeEntryFactory(user_fk=person, project_fk=project, start_time=start, end_time=start + timedelta(hours=hours))
    billed = TimeEntryFactory(user_fk=user, project_fk=project)
    owner = {"project_id": project.id, "client_id": usd_client.id, "created_by": user.id}
    invoice = InvoiceFactory(**owner, currency_code="USD")
    InvoiceTimeService().add_entries(invoice, [billed], created_by=user.id)
    TimeEntryFactory(user_fk=user, project_fk=ProjectFactory(client_id=usd_client.id, hourly_rate=10))
    TimeEntryFactory(user_fk=user, project_fk=ProjectFactory(hourly_rate=1000))  # another client
    db.session.add(TimeEntry(user.id, client_id=usd_client.id, start_time=start, end_time=start + timedelta(hours=2)))
    db.session.commit()
    assert service.our_balance(prepayment, Decimal("9000")) == (Decimal("4620.00"), {}, 0)

    # Of a prepayment for the project only the hours of the project, and none when they are not billed any more
    of_project = Prepayment(client_id=usd_client.id, project_id=project.id, currency_code="USD")
    assert service.our_balance(of_project, Decimal("9000")).amount == 4800
    project.billable = False
    assert service.our_balance(of_project, Decimal("9000")).amount == 9000


def test_our_balance_names_what_it_leaves_out(service, usd_client, user):
    """Hours at a rate in another currency are not converted, and hours without a rate have no amount"""
    usd_client.default_hourly_rate = None
    prepayment = _prepayment(usd_client, "9000")
    for values in ({"currency_code": "EUR"}, {"hourly_rate": None}):
        TimeEntryFactory(user_fk=user, project_fk=ProjectFactory(client_id=usd_client.id, **values))
    db.session.commit()
    assert service.our_balance(prepayment, Decimal("9000")) == (Decimal("9000.00"), {"EUR": 2}, 2)


@pytest.mark.parametrize(
    "currency, used_up, whole_left, own_left",
    [("USD", "", 980, 380), ("USD", "own", 860, 0), ("USD", "own whole", -140, 0), ("EUR", "", 860, 500)],
    ids=["own prepayment", "own one used up", "both used up", "own one in another currency"],
)
def test_same_work_is_taken_off_once(service, usd_client, user, admin_user, currency, used_up, whole_left, own_left):
    """1,000 for all projects, 500 for one of them. Work of 120 there and of 20 elsewhere, first unbilled, then drafted"""
    project, elsewhere = (ProjectFactory(client_id=usd_client.id, hourly_rate=rate) for rate in (60, 10))
    whole = PrepaymentFactory(client=usd_client, amount="1000")
    entries = [TimeEntryFactory(user_fk=user, project_fk=target) for target in (project, elsewhere)]
    db.session.commit()

    def estimates():
        return [item["ours"].amount for item in service.overview(usd_client, admin_user)["prepayments"]]

    assert estimates() == [860]
    draft = InvoiceFactory(client_id=usd_client.id, created_by=user.id, currency_code="USD", tax_rate=0)
    draft.prepayment_id = whole.id
    line = InvoiceItemFactory(invoice_id=draft.id, unit_price=Decimal("20"))
    InvoiceTimeService().link_entries(draft, line, entries[1:])
    draft.calculate_totals()
    db.session.commit()
    assert estimates() == [860]

    own = PrepaymentFactory(client=usd_client, project=project, currency_code=currency, amount="500")
    db.session.commit()
    for name, prepayment in (("own", own), ("whole", whole)):
        if name in used_up:
            assert service.add(prepayment, "refund", _data(str(service.balance(prepayment))), user.id)["success"]
    assert estimates() == [whole_left, own_left]
