"""Money recorded on one invoice or taken from one prepayment at the same moment is counted in full (PostgreSQL).

The row of the invoice or of the prepayment is held while the money is counted, so the second request waits for
the first one and sees it.
Runs when DATABASE_URL is a PostgreSQL database, as in CI; it works in a schema of its own and drops it. SQLite
lets one writer in at a time.
"""

import os
import threading
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from flask import current_app
from sqlalchemy import create_engine, text

from app.config import normalize_database_url

URL = normalize_database_url(os.environ.get("DATABASE_URL", ""))

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not URL.startswith("postgresql"), reason="DATABASE_URL is not a PostgreSQL database"),
]


@pytest.fixture
def pg_app(app_config):
    from app import create_app, db

    schema = f"race_{uuid.uuid4().hex[:8]}"
    engine = create_engine(URL)
    with engine.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    config = dict(app_config)
    config["SQLALCHEMY_DATABASE_URI"] = URL
    config["SQLALCHEMY_ENGINE_OPTIONS"] = {"connect_args": {"options": f"-csearch_path={schema}"}}
    try:
        app = create_app(config)
        with app.app_context():
            # A check of ``integrations`` compares a boolean with a number, which only SQLite accepts
            left_out = {db.metadata.tables["integrations"]}
            for table in db.metadata.sorted_tables:
                if any(key.column.table in left_out for key in table.foreign_keys):
                    left_out.add(table)
            db.metadata.create_all(db.engine, tables=set(db.metadata.sorted_tables) - left_out)
        yield app
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
    finally:
        with engine.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        engine.dispose()


@pytest.fixture
def ids(pg_app):
    """A sent invoice of 1,000 and its user"""
    from app import db
    from app.models import Client, Invoice, Project, User

    with pg_app.app_context():
        user = User(username="race", role="admin")
        client = Client(name="Race Client")
        db.session.add_all([user, client])
        db.session.flush()
        project = Project(name="Race", client_id=client.id)
        db.session.add(project)
        db.session.flush()
        invoice = Invoice(
            invoice_number="RACE-1",
            project_id=project.id,
            client_name=client.name,
            due_date=date.today() + timedelta(days=30),
            created_by=user.id,
            client_id=client.id,
        )
        invoice.subtotal = invoice.total_amount = Decimal("1000.00")
        invoice.status = "sent"
        db.session.add(invoice)
        db.session.commit()
        return {"invoice": invoice.id, "user": user.id}


def _pay(amount, transaction=None):
    def act(invoice, user_id):
        from app.services import PaymentService

        return PaymentService().create_payment(
            invoice.id, Decimal(amount), date.today(), user_id, gateway_transaction_id=transaction
        )

    return act


def _mark_as_paid(invoice, user_id):
    from app import db
    from app.services import InvoiceService

    result = InvoiceService().transition_status(invoice, "paid", actor_id=user_id)
    db.session.commit()
    return result


@pytest.mark.parametrize(
    "first, second",
    [(_pay("400"), _pay("600")), (_mark_as_paid, _pay("300")), (_pay("1000", "tx_1"), _pay("1000", "tx_1"))],
    ids=["two payments", "mark as paid and a payment", "one gateway transaction twice"],
)
def test_money_recorded_at_the_same_moment(pg_app, ids, first, second):
    from app import db
    from app.models import Invoice

    barrier = threading.Barrier(2)
    results = []

    def run(act):
        with pg_app.app_context():
            invoice = db.session.get(Invoice, ids["invoice"])
            barrier.wait(30)
            results.append(act(invoice, ids["user"]).get("success"))
            db.session.remove()

    threads = [threading.Thread(target=run, args=(act,)) for act in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert results == [True, True]
    with pg_app.app_context():
        invoice = db.session.get(Invoice, ids["invoice"])
        state = invoice.amount_paid, invoice.payment_status, invoice.status
        assert state == (Decimal("1000.00"), "fully_paid", "paid")


def _refund_all(service, client, prepayment, data):
    return service.add(prepayment, "refund", data, None)


def _create_another(service, client, prepayment, data):
    from app.services.prepayment_service import Target

    return service.create(client, Target("GEL", None), data, None)


@pytest.mark.parametrize("act, left", [(_refund_all, {"USD": 0}), (_create_another, {"USD": 1800, "GEL": 1800})])
def test_prepayment_changed_twice_at_the_same_moment(pg_app, act, left):
    """What is left is returned once, and two prepayments in one currency are not created"""
    from app import db
    from app.models import Client, Prepayment
    from app.services.prepayment_service import PrepaymentService, ReceiptData, Target

    data = ReceiptData(received_on=date(2026, 1, 5), amount="1800")
    with pg_app.app_context():
        client = Client(name="Race Client", currency_code="USD")
        db.session.add(client)
        db.session.flush()
        prepayment = PrepaymentService().create(client, Target("USD", None), data, None)["prepayment"]
        db.session.commit()
        client_id, prepayment_id = client.id, prepayment.id

    written, second_done = threading.Event(), threading.Event()
    results = []

    def run(first):
        with pg_app.app_context():
            client, prepayment = db.session.get(Client, client_id), db.session.get(Prepayment, prepayment_id)
            if not first:
                written.wait(30)
            mine = data._replace(reference=str(first))  # two refunds, not one that is sent twice
            results.append(act(PrepaymentService(), client, prepayment, mine)["success"])
            if first:  # not committed yet: the second one has to wait and not decide without seeing this
                written.set()
                second_done.wait(1)
            db.session.commit()
            db.session.remove()
        if not first:
            second_done.set()

    threads = [threading.Thread(target=run, args=(first,)) for first in (True, False)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert results == [True, False]
    with pg_app.app_context():
        assert {row.currency_code: PrepaymentService().balance(row) for row in Prepayment.query} == left


def _issue(number):
    def act(invoices, prepayment):
        from app.services import InvoiceService

        return InvoiceService().transition_status(invoices[number], "issued")

    return act


def _reissue(invoices, prepayment):
    from app.services.invoice_correction_service import InvoiceCorrectionError, InvoiceCorrectionService

    try:
        InvoiceCorrectionService().reissue(invoices[0], "Typo", None)
    except InvoiceCorrectionError:
        return {"success": False}
    return {"success": True}


def _return_to_client(invoices, prepayment):
    from app.services.prepayment_service import PrepaymentService, ReceiptData

    return PrepaymentService().add(prepayment, "refund", ReceiptData(date(2026, 1, 6), amount="4800"), None)


def _change_on_page(invoices, prepayment):
    """The same person adds a discount on the page of the draft"""
    web = current_app.test_client()
    with web.session_transaction() as session:
        session["_user_id"] = str(invoices[0].created_by)
    url = f"/invoices/{invoices[0].id}/discount"
    return web.post(url, data={"discount_value": "5"}, headers={"Accept": "application/json"}).get_json()


def _change_lines(invoices, prepayment):
    from app.services import InvoiceService

    line = {"description": "Research", "quantity": 1, "unit_price": 3300}
    return InvoiceService().set_invoice_items(invoices[0].id, invoices[0].created_by, [line], is_admin=True)


def _change_tax(invoices, prepayment):
    from app.services import InvoiceService

    return InvoiceService().update_invoice(invoices[0].id, invoices[0].created_by, tax_rate=20)


@pytest.mark.parametrize(
    "first_act, second, answer, paid, left",
    [
        (_issue(0), _issue(1), True, [3000, 1800], 0),
        (_issue(0), _issue(0), False, [3000, 0], 1800),  # it is paid already
        (_issue(0), _return_to_client, False, [3000, 0], 1800),
        (_issue(0), _change_on_page, False, [3000, 0], 1800),  # only a draft can be changed
        (_issue(0), _change_lines, False, [3000, 0], 1800),
        (_issue(0), _change_tax, False, [3000, 0], 1800),
        (_reissue, _reissue, False, [0, 0], 4800),  # one new draft, not two
    ],
    ids=[
        "another invoice",
        "the same invoice",
        "the money is returned to the client",
        "a discount",
        "its lines",
        "its tax",
        "the invoice is reissued twice",
    ],
)
def test_invoice_is_paid_from_a_prepayment_at_the_same_moment(pg_app, ids, first_act, second, answer, paid, left):
    """The first invoice of 3,000 takes its money from 4,800; the second request sees what the first one did"""
    from app import db
    from app.models import Client, Invoice, Prepayment
    from app.services.prepayment_service import PrepaymentService, ReceiptData, Target

    with pg_app.app_context():
        original = db.session.get(Invoice, ids["invoice"])
        client = db.session.get(Client, original.client_id)
        data = ReceiptData(date(2026, 1, 5), amount="4800")
        prepayment = PrepaymentService().create(client, Target("EUR", None), data, None)["prepayment"]
        invoices = []
        for number in ("RACE-2", "RACE-3"):
            invoice = Invoice(
                invoice_number=number,
                project_id=original.project_id,
                client_name=client.name,
                due_date=original.due_date,
                created_by=ids["user"],
                client_id=client.id,
            )
            invoice.subtotal = invoice.total_amount = Decimal("3000.00")
            invoice.prepayment_id = prepayment.id
            invoices.append(invoice)
        db.session.add_all(invoices)
        if first_act is _reissue:
            _issue(0)(invoices, prepayment)
        db.session.commit()
        prepayment_id, invoice_ids = prepayment.id, [invoice.id for invoice in invoices]

    written, second_done = threading.Event(), threading.Event()
    results = {}

    def run(act, first):
        with pg_app.app_context():
            invoices = [db.session.get(Invoice, invoice_id) for invoice_id in invoice_ids]
            prepayment = db.session.get(Prepayment, prepayment_id)
            if not first:
                written.wait(30)
            results[first] = act(invoices, prepayment)["success"]
            if first:
                written.set()
                second_done.wait(1)
            db.session.commit()
            db.session.remove()
        if not first:
            second_done.set()

    threads = [threading.Thread(target=run, args=args) for args in ((first_act, True), (second, False))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert results == {True: True, False: answer}
    with pg_app.app_context():
        assert [db.session.get(Invoice, invoice_id).amount_paid for invoice_id in invoice_ids] == paid
        assert PrepaymentService().balance(db.session.get(Prepayment, prepayment_id)) == left
