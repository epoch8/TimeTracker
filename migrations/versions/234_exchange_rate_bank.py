"""Publishing day of exchange rates and the central bank they are fetched from

A downgrade drops what these columns hold; no rate is lost. The bank has to be chosen again after the next upgrade.
The publishing day of the fetched rates is gone for good: they then count as entered by hand, so the bank no longer
replaces them.

Revision ID: 234_exchange_rate_bank
Revises: 233_project_client_currency
Create Date: 2026-12-24
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "234_exchange_rate_bank"
down_revision = "233_project_client_currency"
branch_labels = None
depends_on = None

# Empty in existing rows: they were entered by hand, and no bank is asked until one is chosen
COLUMNS = (
    ("exchange_rates", "published_on", sa.Date()),
    ("settings", "exchange_rate_provider", sa.String(length=16)),
    ("settings", "exchange_rate_pivot", sa.String(length=3)),
)


def _has_column(table_name: str, column_name: str) -> bool:
    return column_name in {column["name"] for column in inspect(op.get_bind()).get_columns(table_name)}


def upgrade():
    for table_name, column_name, column_type in COLUMNS:
        if not _has_column(table_name, column_name):
            with op.batch_alter_table(table_name, schema=None) as batch_op:
                batch_op.add_column(sa.Column(column_name, column_type, nullable=True))


def downgrade():
    for table_name, column_name, _column_type in reversed(COLUMNS):
        if _has_column(table_name, column_name):
            with op.batch_alter_table(table_name, schema=None) as batch_op:
                batch_op.drop_column(column_name)
