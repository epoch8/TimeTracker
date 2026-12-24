"""Exchange rates that an invoice uses

Empty in existing invoices: nothing on them is converted. The downgrade stops while an invoice has exchange rates:
without them its expenses would be read in their own currency, and the next recalculation would change its total.

Revision ID: 235_invoice_exchange_rates
Revises: 234_exchange_rate_bank
Create Date: 2026-12-24
"""

import json

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "235_invoice_exchange_rates"
down_revision = "234_exchange_rate_bank"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    return "fx_rates" in {column["name"] for column in inspect(op.get_bind()).get_columns("invoices")}


def upgrade():
    if not _has_column():
        with op.batch_alter_table("invoices", schema=None) as batch_op:
            batch_op.add_column(sa.Column("fx_rates", sa.JSON(), nullable=True))


def downgrade():
    if not _has_column():
        return
    # Compared here and not in SQL: the databases store and compare JSON differently
    rows = op.get_bind().execute(sa.text("SELECT CAST(fx_rates AS TEXT) FROM invoices WHERE fx_rates IS NOT NULL"))
    converted = sum(1 for (rates,) in rows if json.loads(rates))
    if converted:
        raise RuntimeError(
            f"{converted} invoice(s) have amounts converted at an exchange rate. Without the rates their totals would "
            "change, so the column is kept. Restore a backup made before the upgrade instead."
        )
    with op.batch_alter_table("invoices", schema=None) as batch_op:
        batch_op.drop_column("fx_rates")
