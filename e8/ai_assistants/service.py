"""Data for the AI assistants pages: connections, personal tokens, agent hours."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Optional
from urllib.parse import quote

from flask import current_app
from sqlalchemy import func, or_

from app import db
from app.constants import TimeEntrySource
from app.models import ApiToken, OAuthAccessToken, OAuthApplication, TimeEntry, User

PERSONAL_TOKEN_NAME = "AI assistant"
PERSONAL_TOKEN_DAYS = 90


def mcp_server_url() -> Optional[str]:
    """Public MCP address, or None when MCP is not set up on this server."""
    url = (current_app.config.get("MCP_RESOURCE_URL") or "").strip()
    return url or None


def user_scopes() -> str:
    from app.routes.oauth_server import MCP_USER_SCOPES

    return MCP_USER_SCOPES


def cursor_deeplink(url: str) -> str:
    config = base64.b64encode(json.dumps({"url": url}).encode()).decode()
    return f"cursor://anysphere.cursor-deeplink/mcp/install?name=timetracker&config={quote(config)}"


def vscode_deeplink(url: str) -> str:
    payload = json.dumps({"name": "timetracker", "type": "http", "url": url})
    return f"vscode:mcp/install?{quote(payload)}"


def cursor_json(url: str) -> str:
    return json.dumps({"mcpServers": {"timetracker": {"url": url}}}, indent=2)


@dataclass
class Connection:
    user_id: int
    user_name: str
    is_admin: bool
    app_id: int
    app_name: str
    connected_at: Optional[datetime]
    last_used_at: Optional[datetime]


def _live_oauth_filter(now: datetime):
    """Token rows that still give access: not revoked, and access or refresh not expired."""
    return (
        OAuthAccessToken.revoked_at.is_(None),
        or_(
            OAuthAccessToken.expires_at > now,
            OAuthAccessToken.refresh_expires_at > now,
        ),
    )


def oauth_connections(user_id: Optional[int] = None) -> list[Connection]:
    """Live OAuth connections grouped by person and app (one row per pair)."""
    now = datetime.utcnow()
    q = (
        db.session.query(
            OAuthAccessToken.user_id,
            OAuthAccessToken.application_id,
            func.min(OAuthAccessToken.created_at),
            func.max(OAuthAccessToken.last_used_at),
        )
        .filter(*_live_oauth_filter(now))
        .group_by(OAuthAccessToken.user_id, OAuthAccessToken.application_id)
    )
    if user_id is not None:
        q = q.filter(OAuthAccessToken.user_id == user_id)
    rows = q.all()
    if not rows:
        return []
    users = {u.id: u for u in User.query.filter(User.id.in_({r[0] for r in rows})).all()}
    apps = {a.id: a for a in OAuthApplication.query.filter(OAuthApplication.id.in_({r[1] for r in rows})).all()}
    out = []
    for uid, app_id, created, last_used in rows:
        u = users.get(uid)
        a = apps.get(app_id)
        out.append(
            Connection(
                user_id=uid,
                user_name=(u.display_name if u else str(uid)),
                is_admin=bool(u and u.is_admin),
                app_id=app_id,
                app_name=(a.name if a else f"App {app_id}"),
                connected_at=created,
                last_used_at=last_used,
            )
        )
    out.sort(key=lambda c: c.last_used_at or c.connected_at or datetime.min, reverse=True)
    return out


def disconnect_app(user_id: int, application_id: int) -> int:
    """Revoke every live token this person has for this app. Returns how many were revoked."""
    now = datetime.utcnow()
    tokens = OAuthAccessToken.query.filter(
        OAuthAccessToken.user_id == user_id,
        OAuthAccessToken.application_id == application_id,
        OAuthAccessToken.revoked_at.is_(None),
    ).all()
    for t in tokens:
        t.revoked_at = now
    db.session.commit()
    return len(tokens)


def personal_tokens(user_id: Optional[int] = None) -> list[ApiToken]:
    q = ApiToken.query.filter(ApiToken.name == PERSONAL_TOKEN_NAME, ApiToken.is_active.is_(True))
    if user_id is not None:
        q = q.filter(ApiToken.user_id == user_id)
    now = datetime.utcnow()
    return [t for t in q.order_by(ApiToken.created_at.desc()).all() if not t.expires_at or t.expires_at > now]


def create_personal_token(user_id: int) -> str:
    token, plain = ApiToken.create_token(
        user_id=user_id,
        name=PERSONAL_TOKEN_NAME,
        description="Created on Settings › AI assistants",
        scopes=user_scopes(),
        expires_days=PERSONAL_TOKEN_DAYS,
    )
    db.session.add(token)
    db.session.commit()
    return plain


def revoke_personal_token(token_id: int, user_id: Optional[int] = None) -> bool:
    """Deactivate a personal AI token. With user_id, only that person's own token."""
    q = ApiToken.query.filter(ApiToken.id == token_id, ApiToken.name == PERSONAL_TOKEN_NAME)
    if user_id is not None:
        q = q.filter(ApiToken.user_id == user_id)
    token = q.first()
    if not token:
        return False
    token.is_active = False
    db.session.commit()
    return True


def month_start(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def agent_stats(now: Optional[datetime] = None) -> dict:
    """Tiles for the admin page: agent hours this month, unconfirmed agent entries, people connected."""
    start = month_start(now)
    agent = TimeEntry.source == TimeEntrySource.AGENT.value
    seconds = (
        db.session.query(func.coalesce(func.sum(TimeEntry.duration_seconds), 0))
        .filter(agent, TimeEntry.start_time >= start)
        .scalar()
    )
    unconfirmed = 0
    try:
        from app.models.time_entry_approval import ApprovalStatus, TimeEntryApproval

        unconfirmed = (
            db.session.query(func.count(TimeEntryApproval.id))
            .join(TimeEntry, TimeEntry.id == TimeEntryApproval.time_entry_id)
            .filter(agent, TimeEntryApproval.status == ApprovalStatus.PENDING)
            .scalar()
        ) or 0
    except Exception:  # approvals module missing in minimal installs
        current_app.logger.debug("time approvals not available for AI stats", exc_info=True)
    now_utc = datetime.utcnow()
    people = {c.user_id for c in oauth_connections()} | {t.user_id for t in personal_tokens()}
    active_people = User.query.filter(User.is_active.is_(True)).count()
    return {
        "hours": round((seconds or 0) / 3600.0, 1),
        "unconfirmed": unconfirmed,
        "people_connected": len(people),
        "people_active": active_people,
        "as_of": now_utc,
    }
