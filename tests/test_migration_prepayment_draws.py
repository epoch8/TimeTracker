"""Migration 237: payments and invoices paid from a prepayment.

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

PATH = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "237_prepayment_draws.py"


@pytest.fixture
def engine(tmp_path):
    """A database with one row in each of the tables that the migration touches or refers to"""
    engine = sa.create_engine(os.environ.get("MIGRATION_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'm237.sqlite'}")
    tables = sa.MetaData()
    for name in ("prepayments", "invoices", "payments"):
        sa.Table(name, tables, sa.Column("id", sa.Integer, primary_key=True), sa.Column("kept", sa.String(20)))
    tables.create_all(engine)
    with engine.begin() as conn:
        for table in tables.tables.values():
            conn.execute(table.insert().values(id=1, kept="kept"))
    yield engine
    everything = sa.MetaData()
    everything.reflect(engine)
    everything.drop_all(engine)
    engine.dispose()


def _step(engine, name):
    spec = importlib.util.spec_from_file_location("migration_237", PATH)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        getattr(migration, name)()


def test_upgrade_downgrade_and_upgrade(engine):
    """A payment made from a prepayment stops the downgrade; without one the rows stay as they were"""
    for name in ("upgrade", "downgrade", "upgrade", "upgrade"):
        _step(engine, name)
        for table in ("payments", "invoices"):
            columns = {column["name"] for column in sa.inspect(engine).get_columns(table)}
            assert ("prepayment_id" in columns) is (name == "upgrade")
    with engine.begin() as conn:
        assert conn.execute(sa.text("SELECT kept FROM payments")).scalar() == "kept"
        conn.execute(sa.text("UPDATE payments SET prepayment_id = 1"))
    with pytest.raises(RuntimeError, match="prepayments"):
        _step(engine, "downgrade")
