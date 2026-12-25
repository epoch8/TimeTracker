"""Migrations of the currency columns.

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

VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"


def _migration(name):
    spec = importlib.util.spec_from_file_location(f"migration_{name}", VERSIONS / f"{name}.py")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def _engine(tmp_path):
    return sa.create_engine(os.environ.get("MIGRATION_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'test.sqlite'}")


def test_downgrade_stops_while_an_invoice_has_exchange_rates(tmp_path):
    migration, engine = _migration("235_invoice_exchange_rates"), _engine(tmp_path)
    tables = sa.MetaData()
    invoices = sa.Table(
        "invoices", tables, sa.Column("id", sa.Integer, primary_key=True), sa.Column("fx_rates", sa.JSON)
    )
    tables.drop_all(engine)
    tables.create_all(engine)
    rates = {"GEL": {"rate": "0.3867424681904320"}}
    with engine.begin() as conn:
        conn.execute(invoices.insert(), [{"id": 1, "fx_rates": rates}, {"id": 2, "fx_rates": {}}])
    with pytest.raises(RuntimeError, match=r"^1 invoice"):
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
    with engine.connect() as conn:
        assert conn.execute(sa.select(invoices.c.fx_rates).order_by(invoices.c.id)).scalars().all() == [rates, {}]
    tables.drop_all(engine)
    engine.dispose()
