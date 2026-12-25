"""E8-024: AI assistants pages (/settings/ai, /admin/ai-assistants). See design-docs/017."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app import db
from app.constants import TimeEntrySource
from app.models import ApiToken, OAuthAccessToken, OAuthApplication, TimeEntry, User

pytestmark = [pytest.mark.integration]

MCP_URL = "https://tt.example/mcp"


@pytest.fixture
def mcp_on(app):
    app.config["MCP_RESOURCE_URL"] = MCP_URL
    yield
    app.config.pop("MCP_RESOURCE_URL", None)


@pytest.fixture
def other_user(app):
    u = User(username="other-ai", email="other-ai@example.com", role="user")
    u.is_active = True
    db.session.add(u)
    db.session.commit()
    return u


def _oauth_app(owner_id, name="Claude"):
    rec, _ = OAuthApplication.create_application(
        owner_user_id=owner_id,
        name=name,
        redirect_uris=["https://claude.ai/api/mcp/auth_callback"],
        is_confidential=False,
    )
    db.session.add(rec)
    db.session.commit()
    return rec


def _oauth_token(app_rec, user_id, *, revoked=False, expired=False, last_used=None):
    now = datetime.utcnow()
    tok = OAuthAccessToken(
        token_hash=f"h-{app_rec.id}-{user_id}-{now.timestamp()}-{revoked}-{expired}",
        token_prefix="tto_test",
        application_id=app_rec.id,
        user_id=user_id,
        scopes="read:time_entries,write:time_entries",
        expires_at=now - timedelta(hours=1) if expired else now + timedelta(hours=1),
        refresh_expires_at=now - timedelta(hours=1) if expired else now + timedelta(days=30),
        revoked_at=now if revoked else None,
        created_at=now - timedelta(days=2),
        last_used_at=last_used,
    )
    db.session.add(tok)
    db.session.commit()
    return tok


def test_settings_page_without_mcp_shows_notice(app, authenticated_client):
    app.config.pop("MCP_RESOURCE_URL", None)
    r = authenticated_client.get("/settings/ai")
    assert r.status_code == 200
    assert b"MCP is not set up on this server" in r.data
    assert b"Choose your assistant" not in r.data


def test_settings_page_shows_address_and_commands(app, authenticated_client, mcp_on):
    r = authenticated_client.get("/settings/ai")
    assert r.status_code == 200
    body = r.data.decode()
    assert MCP_URL in body
    assert f"claude mcp add --transport http timetracker {MCP_URL}" in body
    assert "cursor://anysphere.cursor-deeplink/mcp/install?name=timetracker" in body
    assert "vscode:mcp/install?" in body
    assert "Member" in body


def test_connected_apps_lists_only_own_live_connections(app, authenticated_client, user, other_user, mcp_on):
    mine = _oauth_app(user.id, "Claude Code")
    theirs = _oauth_app(other_user.id, "Cursor")
    gone = _oauth_app(user.id, "Old app")
    _oauth_token(mine, user.id, last_used=datetime.utcnow())
    _oauth_token(theirs, other_user.id)
    _oauth_token(gone, user.id, revoked=True)

    body = authenticated_client.get("/settings/ai").data.decode()
    assert "Claude Code" in body
    assert "Cursor</td>" not in body
    assert "Old app" not in body


def test_disconnect_revokes_only_own_tokens(app, authenticated_client, user, other_user, mcp_on):
    shared = _oauth_app(user.id, "Claude")
    mine = _oauth_token(shared, user.id)
    theirs = _oauth_token(shared, other_user.id)

    r = authenticated_client.post(f"/settings/ai/apps/{shared.id}/disconnect")
    assert r.status_code == 302
    assert db.session.get(OAuthAccessToken, mine.id).revoked_at is not None
    assert db.session.get(OAuthAccessToken, theirs.id).revoked_at is None


def test_create_personal_token_scope_expiry_and_shown_once(app, authenticated_client, user, mcp_on):
    from app.routes.oauth_server import MCP_USER_SCOPES

    r = authenticated_client.post("/settings/ai/token")
    assert r.status_code == 200
    assert b"you won't see it again" in r.data
    token = ApiToken.query.filter_by(user_id=user.id, name="AI assistant").one()
    assert set(token.scopes.split(",")) == set(MCP_USER_SCOPES.split(","))
    assert timedelta(days=89) < token.expires_at - datetime.utcnow() <= timedelta(days=90)

    again = authenticated_client.get("/settings/ai").data
    assert b"you won't see it again" not in again


def test_revoke_personal_token_only_own_and_labelled(app, authenticated_client, user, other_user, mcp_on):
    own, _ = ApiToken.create_token(user_id=user.id, name="AI assistant", scopes="read:time_entries")
    admin_issued, _ = ApiToken.create_token(user_id=user.id, name="CI", scopes="read:time_entries")
    foreign, _ = ApiToken.create_token(user_id=other_user.id, name="AI assistant", scopes="read:time_entries")
    db.session.add_all([own, admin_issued, foreign])
    db.session.commit()

    assert authenticated_client.post(f"/settings/ai/token/{own.id}/revoke").status_code == 302
    assert authenticated_client.post(f"/settings/ai/token/{admin_issued.id}/revoke").status_code == 404
    assert authenticated_client.post(f"/settings/ai/token/{foreign.id}/revoke").status_code == 404
    assert db.session.get(ApiToken, own.id).is_active is False
    assert db.session.get(ApiToken, admin_issued.id).is_active is True
    assert db.session.get(ApiToken, foreign.id).is_active is True


def test_admin_page_forbidden_for_members(app, authenticated_client):
    assert authenticated_client.get("/admin/ai-assistants").status_code == 403
    assert (
        authenticated_client.post("/admin/ai-assistants/revoke", data={"user_id": 1, "application_id": 1}).status_code
        == 403
    )


def test_admin_sees_all_and_revokes_anyone(app, admin_authenticated_client, other_user, mcp_on):
    rec = _oauth_app(other_user.id, "Cursor")
    tok = _oauth_token(rec, other_user.id)

    body = admin_authenticated_client.get("/admin/ai-assistants").data.decode()
    assert "other-ai" in body or other_user.display_name in body
    assert "Cursor" in body

    r = admin_authenticated_client.post(
        "/admin/ai-assistants/revoke", data={"user_id": other_user.id, "application_id": rec.id}
    )
    assert r.status_code == 302
    assert db.session.get(OAuthAccessToken, tok.id).revoked_at is not None


def test_agent_hours_count_only_agent_entries_this_month(app, user, project):
    from e8.ai_assistants import service

    now = datetime.now()
    this_month = now.replace(day=1, hour=9, minute=0, second=0, microsecond=0) + timedelta(days=1)
    last_month = now.replace(day=1) - timedelta(days=5)

    def entry(start, hours, source):
        e = TimeEntry(user_id=user.id, project_id=project.id, start_time=start, end_time=start + timedelta(hours=hours))
        e.source = source
        e.duration_seconds = int(hours * 3600)
        db.session.add(e)

    entry(this_month, 2, TimeEntrySource.AGENT.value)
    entry(this_month, 3, TimeEntrySource.MANUAL.value)
    entry(last_month, 4, TimeEntrySource.AGENT.value)
    db.session.commit()

    stats = service.agent_stats(now=now)
    assert stats["hours"] == 2.0
