"""Migration 240: a section closed before stays closed, the others follow the default until somebody chooses.

Runs on SQLite by default; set MIGRATION_TEST_DATABASE_URL to run it on PostgreSQL.
"""

import importlib.util
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models.client_portal_customization import ClientPortalCustomization

pytestmark = [pytest.mark.unit, pytest.mark.database]

MIGRATION_PATH = Path(__file__).parents[1] / "migrations" / "versions" / "240_client_portal_sections.py"
OLD = ("show_projects", "show_invoices", "show_time_entries", "show_quotes")
INSERT = "INSERT INTO client_portal_customizations"

meta = sa.MetaData()
clients = sa.Table("clients", meta, sa.Column("id", sa.Integer, primary_key=True))
customizations = sa.Table(
    "client_portal_customizations",
    meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("client_id", sa.Integer, sa.ForeignKey("clients.id"), nullable=False, unique=True),
    sa.Column("primary_color", sa.String(7)),
    *(sa.Column(name, sa.Boolean, nullable=False, server_default="true") for name in OLD),
)


def _run(engine, step):
    spec = importlib.util.spec_from_file_location("migration_240", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.connect() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            getattr(module, step)()
        connection.commit()


def _rows(engine):
    with engine.connect() as connection:
        table = sa.Table("client_portal_customizations", sa.MetaData(), autoload_with=connection)
        return {row["client_id"]: dict(row) for row in connection.execute(sa.select(table)).mappings()}


@pytest.fixture
def engine(tmp_path):
    engine = sa.create_engine(os.environ.get("MIGRATION_TEST_DATABASE_URL") or f"sqlite:///{tmp_path}/test.sqlite")
    meta.drop_all(engine)
    meta.create_all(engine)
    with engine.begin() as connection:
        connection.execute(clients.insert(), [{"id": number} for number in range(1, 6)])
        connection.execute(customizations.insert(), {"client_id": 1, "primary_color": "#112233"})
        connection.execute(customizations.insert(), {"client_id": 2, "show_quotes": False})
    yield engine
    meta.drop_all(engine)
    engine.dispose()


def test_upgrade_keeps_only_what_was_closed(engine):
    _run(engine, "upgrade")
    _run(engine, "upgrade")  # interrupted and started again
    rows = _rows(engine)
    assert rows[1]["primary_color"] == "#112233"
    assert [rows[1][name] for name in OLD] == [None] * 4
    assert [rows[2][name] for name in OLD] == [None, None, None, False]
    added = {name for name in ClientPortalCustomization.__table__.columns.keys() if name.startswith("show_")} - set(OLD)
    added.discard("show_prepayment")  # of a later migration
    assert len(added) == 7 and all(rows[2][name] is None for name in added | {"time_detail"})
    with engine.begin() as connection:
        connection.execute(sa.text(f"{INSERT} (id, client_id) VALUES (3, 3)"))
    assert _rows(engine)[3]["show_projects"] is None


def test_downgrade_names_the_clients_it_opens_sections_for(engine, caplog):
    before = _rows(engine)
    _run(engine, "upgrade")
    with engine.begin() as connection:
        connection.execute(sa.text("UPDATE client_portal_customizations SET show_reports = false WHERE client_id = 1"))
        connection.execute(sa.text(f"{INSERT} (id, client_id, time_detail) VALUES (3, 3, 'summary')"))
        connection.execute(sa.text(f"{INSERT} (id, client_id) VALUES (4, 4)"))
    _run(engine, "downgrade")
    rows = _rows(engine)
    assert {client_id: rows[client_id] for client_id in before} == before
    assert all(rows[4][name] is True for name in OLD)
    assert "[1, 2, 3]" in caplog.text
    with engine.begin() as connection:  # the defaults of the columns are back
        connection.execute(sa.text(f"{INSERT} (id, client_id) VALUES (5, 5)"))
    assert all(_rows(engine)[5][name] is True for name in OLD)
    with engine.begin() as connection:  # clients without a choice may have been limited by the server
        connection.execute(customizations.delete())
    caplog.clear()
    _run(engine, "upgrade")
    _run(engine, "downgrade")
    assert "CLIENT_PORTAL_DEFAULT_SECTIONS" in caplog.text
