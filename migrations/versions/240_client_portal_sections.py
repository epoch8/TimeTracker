"""Add the sections and the time detail of the client portal to client_portal_customizations

Every section gets a column. Empty means that nobody chose, and CLIENT_PORTAL_DEFAULT_SECTIONS decides.
The four columns that existed had no effect, and the form saved "on" even for a cleared checkbox. So "on" was
never a choice and becomes empty, while "off" could only be set on purpose and from now on closes the section.

Revision ID: 240_client_portal_sections
Revises: 239_client_portal_people
Create Date: 2026-12-24
"""

import logging

import sqlalchemy as sa
from alembic import op

revision = "240_client_portal_sections"
down_revision = "239_client_portal_people"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

TABLE = "client_portal_customizations"
OLD = ("show_projects", "show_invoices", "show_time_entries", "show_quotes")
NEW = (
    "show_approvals",
    "show_issues",
    "show_notifications",
    "show_messages",
    "show_documents",
    "show_reports",
    "show_activity",
)

customizations = sa.table(
    TABLE,
    sa.column("client_id", sa.Integer),
    sa.column("time_detail", sa.String),
    *(sa.column(name, sa.Boolean) for name in (*OLD, *NEW)),
)


def _is_upgraded(bind) -> bool:
    return "time_detail" in {column["name"] for column in sa.inspect(bind).get_columns(TABLE)}


def upgrade():
    bind = op.get_bind()
    # With the new columns in place "on" may be a choice made since
    if _is_upgraded(bind):
        return
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        for name in OLD:
            batch_op.alter_column(name, existing_type=sa.Boolean(), nullable=True, server_default=None)
    for name in OLD:
        # "Not off" instead of "on": SQLite keeps the old default of the column as the text 'true'
        bind.execute(customizations.update().where(customizations.c[name].isnot(sa.false())).values({name: None}))
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        for name in NEW:
            batch_op.add_column(sa.Column(name, sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column("time_detail", sa.String(length=20), nullable=True))


def downgrade():
    bind = op.get_bind()
    if not _is_upgraded(bind):
        return
    is_limited = sa.or_(
        customizations.c.time_detail.isnot(None),
        *(customizations.c[name].is_(sa.false()) for name in (*OLD, *NEW)),
    )
    client_ids = sa.select(customizations.c.client_id).where(is_limited).order_by(customizations.c.client_id)
    logger.warning(
        "The previous version shows every section and all tracked time to every client with an open portal. "
        "Clients for whom a section was closed or the hours were limited on the client page: %s. Clients limited only "
        "by CLIENT_PORTAL_DEFAULT_SECTIONS or CLIENT_PORTAL_DEFAULT_TIME_DETAIL are not in this list. "
        "Close the portal of a client to keep the rest from it.",
        list(bind.scalars(client_ids)) or "none",
    )
    for name in OLD:
        bind.execute(customizations.update().where(customizations.c[name].is_(None)).values({name: True}))
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        for name in OLD:
            batch_op.alter_column(name, existing_type=sa.Boolean(), nullable=False, server_default="true")
        for name in (*NEW, "time_detail"):
            batch_op.drop_column(name)
