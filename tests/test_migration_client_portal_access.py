"""Migration 238: portals that users are allowed to open stay open, and nobody else gets in.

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

MIGRATION_PATH = Path(__file__).parents[1] / "migrations" / "versions" / "238_client_portal_access.py"

meta = sa.MetaData()
clients = sa.Table(
    "clients",
    meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("name", sa.String(200)),
    sa.Column("status", sa.String(20), nullable=False),
    sa.Column("portal_enabled", sa.Boolean, nullable=False),
    sa.Column("portal_username", sa.String(80), unique=True),
    sa.Column("portal_password_hash", sa.String(255)),
    sa.Column("password_setup_token", sa.String(100)),
)
users = sa.Table(
    "users",
    meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("is_active", sa.Boolean, nullable=False),
    sa.Column("client_id", sa.Integer, sa.ForeignKey("clients.id", name="fk_users_client_id")),
    sa.Column("client_portal_enabled", sa.Boolean, nullable=False),
)
api_tokens = sa.Table(
    "api_tokens",
    meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("client_id", sa.Integer, sa.ForeignKey("clients.id", name="fk_api_tokens_client_id")),
    sa.Column("is_active", sa.Boolean, nullable=False),
)

OPEN, CLOSED = True, False
# id: name, status, portal, username, password, setup link
CLIENTS = {
    1: ("Portal user", "active", CLOSED, None, None, None),
    2: ("Portal user, old login kept", "active", CLOSED, "old-login", "old-hash", "old-link"),
    3: ("Deactivated user", "active", CLOSED, None, None, None),
    4: ("User without portal", "active", CLOSED, None, None, None),
    5: ("Nobody", "active", CLOSED, "login", "hash", None),
    6: ("Inactive client", "inactive", CLOSED, None, None, None),
    7: ("Own login", "active", OPEN, "own-login", "own-hash", "own-link"),
    8: ("Open without a login", "active", OPEN, None, None, None),
}
OPENED = {1, 2}
# client, is_active, client_portal_enabled
USERS = [(1, True, True), (1, False, True), (2, True, True), (3, False, True), (4, True, False), (6, True, True)]


def _load_migration():
    spec = importlib.util.spec_from_file_location("migration_238", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine, step):
    with engine.connect() as connection:
        if connection.dialect.name == "sqlite":
            # The test suite switches foreign keys on, the app doesn't, and a batch operation rebuilds the table
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.commit()
        with Operations.context(MigrationContext.configure(connection)):
            getattr(_load_migration(), step)()
        connection.commit()


def _clients(engine):
    with engine.connect() as connection:
        rows = connection.execute(sa.text("SELECT * FROM clients ORDER BY id")).mappings()
        return {row["id"]: dict(row) for row in rows}


@pytest.fixture
def engine(tmp_path):
    engine = sa.create_engine(os.environ.get("MIGRATION_TEST_DATABASE_URL") or f"sqlite:///{tmp_path}/test.sqlite")
    meta.drop_all(engine)
    meta.create_all(engine)
    names = ("name", "status", "portal_enabled", "portal_username", "portal_password_hash", "password_setup_token")
    with engine.begin() as connection:
        connection.execute(
            clients.insert(), [{"id": i, **dict(zip(names, row, strict=True))} for i, row in CLIENTS.items()]
        )
        connection.execute(
            users.insert(), [{"client_id": c, "is_active": a, "client_portal_enabled": p} for c, a, p in USERS]
        )
        connection.execute(api_tokens.insert(), [{"client_id": i, "is_active": True} for i in [*CLIENTS, None]])
        connection.execute(api_tokens.insert(), {"client_id": 1, "is_active": False})
    yield engine
    meta.drop_all(engine)
    engine.dispose()


def test_upgrade_keeps_users_in_and_opens_nothing_else(engine, caplog):
    caplog.set_level("INFO", logger="alembic.runtime.migration")
    before = _clients(engine)
    _run(engine, "upgrade")
    after = _clients(engine)
    keys = {row.pop("portal_session_key") for row in after.values()}
    assert len(keys) == len(CLIENTS) and all(keys)
    assert {i for i, row in after.items() if row["portal_enabled"]} == OPENED | {7, 8}
    # Nobody else changes, and the old login of client 2 is not brought back
    assert (after[2]["portal_username"], after[2]["portal_password_hash"]) == ("old-login", None)
    assert after[2]["password_setup_token"] is None
    assert all(after[i] == before[i] for i in CLIENTS if i not in OPENED)
    with engine.connect() as connection:
        active = set(connection.scalars(sa.select(api_tokens.c.client_id).where(api_tokens.c.is_active)))
    # A token worked only with a login and a password; 7 has both, None is not bound to a client
    assert active == {7, None}
    assert "switched off: [1, 2, 3, 4, 5, 6, 8]" in caplog.text


def test_downgrade_keeps_the_data_and_names_the_portals_it_opens(engine, caplog):
    _run(engine, "upgrade")
    with engine.begin() as connection:
        connection.execute(clients.update().where(clients.c.id.in_([1, 5, 7])).values(portal_enabled=False))
    upgraded = _clients(engine)
    _run(engine, "downgrade")
    # Nobody but the login of the client itself could open 5 and 7
    assert "closed portals again: [1]" in caplog.text
    for row in upgraded.values():
        del row["portal_session_key"]
    assert _clients(engine) == upgraded
