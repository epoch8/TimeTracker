"""Add the prepayment section of the client portal to client_portal_customizations

Empty means that nobody chose, and CLIENT_PORTAL_DEFAULT_SECTIONS decides.

Revision ID: 241_client_portal_prepayment_section
Revises: 240_client_portal_sections
Create Date: 2026-12-24
"""

import sqlalchemy as sa
from alembic import op

revision = "241_client_portal_prepayment_section"
down_revision = "240_client_portal_sections"
branch_labels = None
depends_on = None

TABLE = "client_portal_customizations"
COLUMN = "show_prepayment"


def _is_upgraded() -> bool:
    return COLUMN in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade():
    if _is_upgraded():
        return
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        batch_op.add_column(sa.Column(COLUMN, sa.Boolean(), nullable=True))


def downgrade():
    if not _is_upgraded():
        return
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        batch_op.drop_column(COLUMN)
