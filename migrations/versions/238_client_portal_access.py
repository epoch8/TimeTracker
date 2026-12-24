"""Add clients.portal_session_key and enable the portals that have active users

The switch on the client page decides for users with portal access too, so the portals of active clients that have
such active users are enabled here. The client's own login stays off there.
API tokens bound to a client without a working portal login are switched off.
Every client gets a session key, so everybody signs in to the portal once more after the update.

Revision ID: 238_client_portal_access
Revises: 237_prepayment_draws
Create Date: 2026-12-23
"""

import logging
import secrets

import sqlalchemy as sa
from alembic import op

revision = "238_client_portal_access"
down_revision = "237_prepayment_draws"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

clients = sa.table(
    "clients",
    sa.column("id", sa.Integer),
    sa.column("status", sa.String),
    sa.column("portal_enabled", sa.Boolean),
    sa.column("portal_username", sa.String),
    sa.column("portal_password_hash", sa.String),
    sa.column("password_setup_token", sa.String),
    sa.column("portal_session_key", sa.String),
)
users = sa.table(
    "users",
    sa.column("client_id", sa.Integer),
    sa.column("is_active", sa.Boolean),
    sa.column("client_portal_enabled", sa.Boolean),
)
api_tokens = sa.table(
    "api_tokens", sa.column("id", sa.Integer), sa.column("client_id", sa.Integer), sa.column("is_active", sa.Boolean)
)


def _has_session_key(bind) -> bool:
    return "portal_session_key" in {column["name"] for column in sa.inspect(bind).get_columns("clients")}


def _closed_with_portal_users(bind) -> list:
    """Active clients with a disabled portal and active users with portal access."""
    portal_users = sa.select(users.c.client_id).where(
        users.c.client_id.isnot(None), users.c.is_active.is_(sa.true()), users.c.client_portal_enabled.is_(sa.true())
    )
    closed = (
        sa.select(clients.c.id)
        .where(clients.c.status == "active", clients.c.portal_enabled.is_(sa.false()), clients.c.id.in_(portal_users))
        .order_by(clients.c.id)
    )
    return list(bind.scalars(closed))


def upgrade():
    bind = op.get_bind()
    # With the column in place the portals were opened before, and some may have been closed on purpose since
    if _has_session_key(bind):
        return
    with op.batch_alter_table("clients", schema=None) as batch_op:
        batch_op.add_column(sa.Column("portal_session_key", sa.String(length=43), nullable=True))

    # Portal tokens needed an enabled portal with a login and a password: those it refused are switched off
    has_login = sa.and_(
        clients.c.portal_enabled.is_(sa.true()),
        clients.c.portal_username.isnot(None),
        clients.c.portal_password_hash.isnot(None),
    )
    without_login = sa.select(clients.c.id).where(sa.not_(has_login))
    unused = sa.and_(api_tokens.c.client_id.in_(without_login), api_tokens.c.is_active.is_(sa.true()))
    token_ids = bind.scalars(sa.select(api_tokens.c.id).where(unused).order_by(api_tokens.c.id)).all()
    if token_ids:
        bind.execute(api_tokens.update().where(unused).values(is_active=False))
        logger.info("Portal API tokens of clients without a portal login were switched off: %s", list(token_ids))

    to_open = _closed_with_portal_users(bind)
    for client_id in bind.scalars(sa.select(clients.c.id)).all():
        key = secrets.token_urlsafe(32)
        bind.execute(clients.update().where(clients.c.id == client_id).values(portal_session_key=key))
    if to_open:
        # Only the users come in: a login of the client itself stays closed
        bind.execute(
            clients.update()
            .where(clients.c.id.in_(to_open))
            .values(portal_enabled=True, portal_password_hash=None, password_setup_token=None)
        )
        logger.info("Client portal enabled for clients that have portal users: %s", to_open)


def downgrade():
    bind = op.get_bind()
    # The portals that the upgrade enabled stay enabled. Those closed since then are listed for the administrator.
    reopened = _closed_with_portal_users(bind)
    if reopened:
        logger.warning(
            "Check the users of these closed portals again: %s. Deactivate those who should stay out. "
            "The next upgrade enables the portals of clients that still have active portal users.",
            reopened,
        )
    if _has_session_key(bind):
        with op.batch_alter_table("clients", schema=None) as batch_op:
            batch_op.drop_column("portal_session_key")
