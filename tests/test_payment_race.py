"""Money recorded on one invoice at the same moment is counted in full (PostgreSQL).

The invoice row is held while a payment is counted, so the second payment waits for the first one and sees it.
Runs when DATABASE_URL is a PostgreSQL database, as in CI; it works in a schema of its own and drops it. SQLite
lets one writer in at a time.
"""

import os
import threading
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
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
