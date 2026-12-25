"""Migration 239: the provider's ID of a person is there once, and the people of a client go with the client.

Runs on SQLite by default; set MIGRATION_TEST_DATABASE_URL to run it on PostgreSQL.
"""

import importlib.util
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

pytestmark = [pytest.mark.unit, pytest.mark.database]

MIGRATION_PATH = Path(__file__).parents[1] / "migrations" / "versions" / "239_client_portal_people.py"
PERSON = (
    "INSERT INTO client_portal_people (issuer, subject, client_id, granted_by, portal_session_key, first_seen_at,"
    " last_seen_at) VALUES (:issuer, :subject, :client, 1, 'key', '2026-12-24 10:00:00', '2026-12-24 10:00:00')"
)


def _run(engine, step):
    spec = importlib.util.spec_from_file_location("migration_239", MIGRATION_PATH)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        getattr(migration, step)()


def test_person_is_unique_and_belongs_to_a_client(tmp_path):
    url = os.environ.get("MIGRATION_TEST_DATABASE_URL") or f"sqlite:///{tmp_path}/test.sqlite"
    # No pool: conftest.py enforces the foreign keys of SQLite on a new connection, and only until it loses a table
    engine = sa.create_engine(url, poolclass=sa.pool.NullPool)
    meta = sa.MetaData()
    clients, users = (
        sa.Table(name, meta, sa.Column("id", sa.Integer, primary_key=True)) for name in ("clients", "users")
    )
    meta.drop_all(engine)
    meta.create_all(engine)
    try:
        with engine.begin() as connection:
            connection.execute(clients.insert(), [{"id": 1}, {"id": 2}])
            connection.execute(users.insert(), [{"id": 1}])
        for step in ("upgrade", "downgrade", "downgrade", "upgrade", "upgrade"):
            _run(engine, step)
        people = [("one", "pat", 1), ("one", "sam", 2), ("two", "pat", None)]
        with engine.begin() as connection:
            for issuer, subject, client in people:
                connection.execute(sa.text(PERSON), {"issuer": issuer, "subject": subject, "client": client})
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(sa.text(PERSON), {"issuer": "one", "subject": "pat", "client": 2})
        with engine.begin() as connection:
            connection.execute(clients.delete().where(clients.c.id == 1))
            connection.execute(users.delete())
            rows = connection.execute(
                sa.text("SELECT issuer, subject, granted_by FROM client_portal_people ORDER BY id")
            )
            assert rows.all() == [("one", "sam", None), ("two", "pat", None)]
        _run(engine, "downgrade")
    finally:
        meta.drop_all(engine)
        engine.dispose()
