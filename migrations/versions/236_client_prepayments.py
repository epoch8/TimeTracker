"""Prepayments of clients

Revision ID: 236_client_prepayments
Revises: 235_invoice_exchange_rates
Create Date: 2026-12-24
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import JSONB

revision = "236_client_prepayments"
down_revision = "235_invoice_exchange_rates"
branch_labels = None
depends_on = None

MODULE = "prepayments"
SETTINGS = sa.table(
    "settings",
    sa.column("id", sa.Integer),
    sa.column("disabled_module_ids", sa.JSON().with_variant(JSONB(), "postgresql")),
)


def _has_table(name: str) -> bool:
    return name in inspect(op.get_bind()).get_table_names()


def _key(table_name: str, column_name: str, target: str, **options) -> sa.ForeignKey:
    return sa.ForeignKey(f"{target}.id", name=f"fk_{table_name}_{column_name}", **options)


def _switch_module(off: bool) -> None:
    """Switch the module off in the settings that are there, or remove it from them again."""
    bind = op.get_bind()
    for row in bind.execute(sa.select(SETTINGS)).all():
        disabled = [module for module in row.disabled_module_ids or [] if module != MODULE]
        values = {"disabled_module_ids": disabled + [MODULE] if off else disabled}
        bind.execute(sa.update(SETTINGS).where(SETTINGS.c.id == row.id).values(values))


def upgrade():
    if not _has_table("prepayments"):
        op.create_table(
            "prepayments",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("client_id", sa.Integer(), _key("prepayments", "client_id", "clients"), nullable=False),
            sa.Column("project_id", sa.Integer(), _key("prepayments", "project_id", "projects"), nullable=True),
            sa.Column("currency_code", sa.String(length=3), nullable=False),
            sa.Column(
                "created_by",
                sa.Integer(),
                _key("prepayments", "created_by", "users", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_prepayments_client_id", "prepayments", ["client_id"])
        op.create_index("ix_prepayments_project_id", "prepayments", ["project_id"])
        # An administrator switches the module on. For a new installation the preset chosen in the setup decides
        _switch_module(off=True)

    if not _has_table("prepayment_receipts"):
        name = "prepayment_receipts"
        op.create_table(
            name,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("prepayment_id", sa.Integer(), _key(name, "prepayment_id", "prepayments"), nullable=False),
            sa.Column("kind", sa.String(length=10), nullable=False),
            sa.Column("received_on", sa.Date(), nullable=False),
            sa.Column("amount", sa.Numeric(12, 2), nullable=False),
            sa.Column("original_currency", sa.String(length=3), nullable=True),
            sa.Column("original_amount", sa.Numeric(12, 2), nullable=True),
            sa.Column("exchange_rate", sa.Numeric(18, 8), nullable=True),
            sa.Column("exchange_rate_text", sa.String(length=64), nullable=True),
            sa.Column(
                "client_entity_id", sa.Integer(), _key(name, "client_entity_id", "client_entities"), nullable=True
            ),
            sa.Column(
                "billing_entity_id", sa.Integer(), _key(name, "billing_entity_id", "billing_entities"), nullable=True
            ),
            sa.Column("reference", sa.String(length=100), nullable=True),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column(
                "created_by", sa.Integer(), _key(name, "created_by", "users", ondelete="SET NULL"), nullable=True
            ),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.CheckConstraint("kind IN ('receipt', 'refund')", name="ck_prepayment_receipts_kind"),
            sa.CheckConstraint("amount > 0", name="ck_prepayment_receipts_amount"),
            sa.CheckConstraint(
                "(original_currency IS NULL AND original_amount IS NULL AND exchange_rate IS NULL"
                " AND exchange_rate_text IS NULL) OR (original_currency IS NOT NULL AND original_amount IS NOT NULL"
                " AND exchange_rate IS NOT NULL AND exchange_rate_text IS NOT NULL)",
                name="ck_prepayment_receipts_original",
            ),
        )
        op.create_index("ix_prepayment_receipts_prepayment_id", name, ["prepayment_id"])


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM prepayment_receipts")).first():
        raise RuntimeError(
            "Clients have prepayments: a downgrade would delete the record of their money. "
            "Delete the prepayments in the application first, or keep this version."
        )
    op.drop_table("prepayment_receipts")
    op.drop_table("prepayments")
    _switch_module(off=False)
