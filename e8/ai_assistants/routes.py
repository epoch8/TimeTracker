"""Routes: /settings/ai for everyone, /admin/ai-assistants for admins."""

from __future__ import annotations

from flask import abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from e8.ai_assistants import e8_ai_assistants_bp as bp
from e8.ai_assistants import service

REVIEW_ENDPOINT = "time_approvals.list_approvals"


def _admin_only():
    if not current_user.is_admin:
        abort(403)


@bp.route("/settings/ai", methods=["GET"])
@login_required
def settings():
    url = service.mcp_server_url()
    return render_template(
        "e8_ai/settings.html",
        mcp_url=url,
        cursor_link=service.cursor_deeplink(url) if url else None,
        vscode_link=service.vscode_deeplink(url) if url else None,
        cursor_json=service.cursor_json(url) if url else None,
        connections=service.oauth_connections(user_id=current_user.id),
        tokens=service.personal_tokens(user_id=current_user.id),
        new_token=None,
        token_days=service.PERSONAL_TOKEN_DAYS,
    )


@bp.route("/settings/ai/apps/<int:application_id>/disconnect", methods=["POST"])
@login_required
def disconnect(application_id: int):
    n = service.disconnect_app(current_user.id, application_id)
    flash("App disconnected." if n else "Nothing to disconnect.", "success" if n else "info")
    return redirect(url_for("e8_ai_assistants.settings"))


@bp.route("/settings/ai/token", methods=["POST"])
@login_required
def create_token():
    url = service.mcp_server_url()
    if not url:
        abort(404)
    plain = service.create_personal_token(current_user.id)
    # Shown once on this response only; never stored in plain text.
    return render_template(
        "e8_ai/settings.html",
        mcp_url=url,
        cursor_link=service.cursor_deeplink(url),
        vscode_link=service.vscode_deeplink(url),
        cursor_json=service.cursor_json(url),
        connections=service.oauth_connections(user_id=current_user.id),
        tokens=service.personal_tokens(user_id=current_user.id),
        new_token=plain,
        token_days=service.PERSONAL_TOKEN_DAYS,
    )


@bp.route("/settings/ai/token/<int:token_id>/revoke", methods=["POST"])
@login_required
def revoke_token(token_id: int):
    ok = service.revoke_personal_token(token_id, user_id=current_user.id)
    if not ok:
        abort(404)
    flash("Token revoked.", "success")
    return redirect(url_for("e8_ai_assistants.settings"))


@bp.route("/admin/ai-assistants", methods=["GET"])
@login_required
def admin():
    _admin_only()
    person = request.args.get("person", type=int)
    connections = service.oauth_connections()
    tokens = service.personal_tokens()
    people = sorted({(c.user_id, c.user_name) for c in connections}, key=lambda p: p[1].lower())
    if person:
        connections = [c for c in connections if c.user_id == person]
        tokens = [t for t in tokens if t.user_id == person]
    from app.routes.oauth_server import _MCP_DCR_REDIRECT_ALLOW_PREFIXES

    try:
        review_url = url_for(REVIEW_ENDPOINT)
    except Exception:  # time approvals module not installed
        current_app.logger.debug("time approvals endpoint not available", exc_info=True)
        review_url = None

    return render_template(
        "e8_ai/admin.html",
        stats=service.agent_stats(),
        connections=connections,
        tokens=tokens,
        people=people,
        person=person,
        allowed_prefixes=_MCP_DCR_REDIRECT_ALLOW_PREFIXES,
        mcp_url=service.mcp_server_url(),
        review_url=review_url,
    )


@bp.route("/admin/ai-assistants/revoke", methods=["POST"])
@login_required
def admin_revoke():
    _admin_only()
    token_id = request.form.get("api_token_id", type=int)
    if token_id:
        ok = service.revoke_personal_token(token_id)
    else:
        user_id = request.form.get("user_id", type=int)
        application_id = request.form.get("application_id", type=int)
        if not user_id or not application_id:
            abort(400)
        ok = service.disconnect_app(user_id, application_id) > 0
    flash("Access revoked." if ok else "Nothing to revoke.", "success" if ok else "info")
    return redirect(url_for("e8_ai_assistants.admin"))
