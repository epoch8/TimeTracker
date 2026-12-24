"""Migration 236: prepayments of clients.

Runs on SQLite by default; set MIGRATION_TEST_DATABASE_URL to run it on PostgreSQL.
"""

import importlib.util
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects.postgresql import JSONB

pytestmark = [pytest.mark.unit, pytest.mark.database]

PATH = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "236_client_prepayments.py"
OLD_TABLES = ("clients", "projects", "users", "client_entities", "billing_entities", "settings")
MODULES = sa.JSON().with_variant(JSONB(), "postgresql")


@pytest.fixture
def step(tmp_path):
    """Run ``upgrade`` or ``downgrade`` on a database with one row in each of the tables that are there before"""
    spec = importlib.util.spec_from_file_location("migration_236", PATH)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine(os.environ.get("MIGRATION_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'm236.sqlite'}")
    tables = sa.MetaData()
    for name in OLD_TABLES:
        extra = [sa.Column("disabled_module_ids", MODULES)] if name == "settings" else []
        sa.Table(name, tables, sa.Column("id", sa.Integer, primary_key=True), sa.Column("kept", sa.String(20)), *extra)
    tables.create_all(engine)
    with engine.begin() as conn:
        for name in OLD_TABLES:
            conn.execute(tables.tables[name].insert().values(id=1, kept="kept"))
        conn.execute(tables.tables["settings"].update().values(disabled_module_ids=["kiosk"]))

    def run(name):
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            getattr(migration, name)()
        return sa.inspect(engine)

    run.engine, run.settings = engine, tables.tables["settings"]
    yield run
    everything = sa.MetaData()
    everything.reflect(engine)
    everything.drop_all(engine)
    engine.dispose()


def test_upgrade_downgrade_and_upgrade(step):
    """The module is off after an update; other modules and all rows stay as they were"""
    for name in ("upgrade", "downgrade", "upgrade", "upgrade"):
        inspector = step(name)
        there = name == "upgrade"
        assert ({"prepayments", "prepayment_receipts"} <= set(inspector.get_table_names())) is there
        with step.engine.connect() as conn:
            modules, kept = conn.execute(sa.select(step.settings.c.disabled_module_ids, step.settings.c.kept)).one()
        assert (modules, kept) == (["kiosk", "prepayments"] if there else ["kiosk"], "kept")


def test_downgrade_does_not_erase_money(step):
    step("upgrade")
    with step.engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO prepayments (id, client_id, currency_code, created_at, updated_at)"
                " VALUES (1, 1, 'USD', '2026-01-05', '2026-01-05')"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO prepayment_receipts (prepayment_id, kind, received_on, amount, created_at)"
                " VALUES (1, 'receipt', '2026-01-05', 12000, '2026-01-05')"
            )
        )
    with pytest.raises(RuntimeError, match="prepayments"):
        step("downgrade")
    assert "prepayment_receipts" in sa.inspect(step.engine).get_table_names()
