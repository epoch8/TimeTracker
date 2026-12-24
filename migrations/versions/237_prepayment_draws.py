"""Payments and invoices paid from a client's prepayment

Revision ID: 237_prepayment_draws
Revises: 236_client_prepayments
Create Date: 2026-12-24
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "237_prepayment_draws"
down_revision = "236_client_prepayments"
branch_labels = None
depends_on = None

AMOUNTS = ("prepayment_drawn", "prepayment_amount_due", "prepayment_balance_after")


def _has_column(table_name: str, column_name: str) -> bool:
    return column_name in {column["name"] for column in inspect(op.get_bind()).get_columns(table_name)}


def upgrade():
    if not _has_column("payments", "prepayment_id"):
        with op.batch_alter_table("payments", schema=None) as batch_op:
            batch_op.add_column(sa.Column("prepayment_id", sa.Integer(), nullable=True))
            batch_op.create_foreign_key("fk_payments_prepayment_id", "prepayments", ["prepayment_id"], ["id"])
            batch_op.create_index("ix_payments_prepayment_id", ["prepayment_id"])
    if not _has_column("invoices", "prepayment_id"):
        with op.batch_alter_table("invoices", schema=None) as batch_op:
            batch_op.add_column(sa.Column("prepayment_id", sa.Integer(), nullable=True))
            batch_op.create_foreign_key(
                "fk_invoices_prepayment_id", "prepayments", ["prepayment_id"], ["id"], ondelete="SET NULL"
            )
            batch_op.create_index("ix_invoices_prepayment_id", ["prepayment_id"])
            for column_name in AMOUNTS:
                batch_op.add_column(sa.Column(column_name, sa.Numeric(12, 2), nullable=True))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM payments WHERE prepayment_id IS NOT NULL")).first():
        raise RuntimeError(
            "Invoices are paid from prepayments: a downgrade would forget it, and the prepayments would look unused. "
            "Keep this version, or restore the backup of the database from before the update."
        )
    with op.batch_alter_table("invoices", schema=None) as batch_op:
        for column_name in reversed(AMOUNTS):
            batch_op.drop_column(column_name)
        batch_op.drop_index("ix_invoices_prepayment_id")
        batch_op.drop_constraint("fk_invoices_prepayment_id", type_="foreignkey")
        batch_op.drop_column("prepayment_id")
    with op.batch_alter_table("payments", schema=None) as batch_op:
        batch_op.drop_index("ix_payments_prepayment_id")
        batch_op.drop_constraint("fk_payments_prepayment_id", type_="foreignkey")
        batch_op.drop_column("prepayment_id")
