"""People who sign in to the client portal through OIDC, with the client whose portal they may open

Revision ID: 239_client_portal_people
Revises: 238_client_portal_access
Create Date: 2026-12-24
"""

import sqlalchemy as sa
from alembic import op

revision = "239_client_portal_people"
down_revision = "238_client_portal_access"
branch_labels = None
depends_on = None

TABLE = "client_portal_people"


def _has_table() -> bool:
    return TABLE in sa.inspect(op.get_bind()).get_table_names()


def upgrade():
    if _has_table():
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("issuer", sa.String(length=255), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column(
            "client_id",
            sa.Integer(),
            sa.ForeignKey("clients.id", name=f"fk_{TABLE}_client_id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("email", sa.String(length=200), nullable=True),
        sa.Column("name", sa.String(length=200), nullable=True),
        sa.Column("portal_session_key", sa.String(length=43), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(), nullable=False),
        sa.Column(
            "granted_by",
            sa.Integer(),
            sa.ForeignKey("users.id", name=f"fk_{TABLE}_granted_by", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("granted_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("issuer", "subject", name=f"uq_{TABLE}_issuer_subject"),
        sqlite_autoincrement=True,  # an ID is never used again, as on PostgreSQL
    )
    op.create_index(f"ix_{TABLE}_client_id", TABLE, ["client_id"])


def downgrade():
    # Who may open which portal is lost: after another upgrade everybody waits for access again
    if _has_table():
        op.drop_table(TABLE)
