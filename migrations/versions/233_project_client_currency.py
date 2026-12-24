"""Currency of projects and clients

A downgrade drops the currencies chosen, no amount is lost: they have to be chosen again after the next upgrade.

Revision ID: 233_project_client_currency
Revises: 232_client_billable_expand_details
Create Date: 2026-12-23
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "233_project_client_currency"
down_revision = "232_client_billable_expand_details"
branch_labels = None
depends_on = None

# Empty in existing rows: no currency is guessed
TABLES = ("projects", "clients")


def _has_column(table_name: str, column_name: str) -> bool:
    return column_name in {column["name"] for column in inspect(op.get_bind()).get_columns(table_name)}


def upgrade():
    for table_name in TABLES:
        if not _has_column(table_name, "currency_code"):
            with op.batch_alter_table(table_name, schema=None) as batch_op:
                batch_op.add_column(sa.Column("currency_code", sa.String(length=3), nullable=True))


def downgrade():
    for table_name in reversed(TABLES):
        if _has_column(table_name, "currency_code"):
            with op.batch_alter_table(table_name, schema=None) as batch_op:
                batch_op.drop_column("currency_code")
