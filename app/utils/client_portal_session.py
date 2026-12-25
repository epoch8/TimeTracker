"""Who may open the client portal: the one place that decides it, for every way to sign in."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional

from flask import current_app, flash, g, request, session, url_for
from flask.helpers import redirect
from flask_babel import gettext as _
from flask_login import current_user, login_user, logout_user
from werkzeug.wrappers import Response

from app import db
from app.models import Client, ClientPortalPerson, User
from app.utils.auth_method import client_passwords_allowed, client_sso_enabled

_NATIVE_CLIENT_ALLOWED_ENDPOINTS = frozenset(
    {
        "auth.login",
        "auth.logout",
        "static",
        "setup.initial_setup",
        "main.health_check",
        "main.readiness_check",
    }
)
# Nothing of a client is shown here, and signing out does its own cleaning
_UNCHECKED_ENDPOINTS = frozenset(
    {"static", "main.health_check", "main.readiness_check", "auth.logout", "client_portal.logout"}
)
# Pages for people who are not signed in: an ended session is dropped and the page opens
_PUBLIC_ENDPOINTS = frozenset(
    {
        "auth.login",
        "auth.login_oidc",
        "auth.oidc_callback",
        "auth.forgot_password",
        "auth.reset_password",
        "auth_saml.saml_login",
        "auth_saml.saml_acs",
        "client_portal.login",
        "client_portal.set_password",
        "client_portal.survey_response",
    }
)

_SESSION_KEY = "client_portal_key"
_SESSION_SINCE = "client_portal_since"
# Who signed in through OIDC, not with a portal password: the ID of the person and the key of the access given then
_SESSION_PERSON = "client_portal_person_id"
_SESSION_PERSON_KEY = "client_portal_person_key"


@dataclass(frozen=True)
class PortalAccess:
    """The answer for the current browser. ``client`` is set only when its portal may be opened."""

    client: Optional[Client] = None
    user: Optional[User] = None
    is_closed: bool = False
    # The sign-in is over: the password changed, the person was removed, the portal closed or time is up
    is_ended: bool = False

    @property
    def ends_sign_in(self) -> bool:
        """Whether the person has to be signed out. A staff user who may also view a portal keeps the app."""
        return (self.is_closed or self.is_ended) and (self.user is None or self.user.portal_only)


def resolve_portal_access() -> PortalAccess:
    """Decide whether this browser may open a client portal. An error is raised, never taken for a yes."""
    restored_id = current_user.get_id()  # also brings back a "remember me" login of a staff user
    client_id = session.get("client_portal_id")
    if client_id:
        return _access(db.session.get(Client, client_id))

    user_id = session.get("_user_id") or restored_id
    user = db.session.get(User, int(user_id)) if str(user_id or "").isdecimal() else None
    if user is None or not user.is_active or not user.is_client_portal_user:
        return PortalAccess()
    return _access(db.session.get(Client, user.client_id), user)


def _access(client: Optional[Client], user: Optional[User] = None) -> PortalAccess:
    # Closed goes first: "sign in again" would send the person round in circles
    if client is None or not client.portal_open:
        return PortalAccess(user=user, is_closed=True)
    if (user is None or user.portal_only) and not _is_sign_in_current(client):
        return PortalAccess(user=user, is_ended=True)
    if user is None and not _is_way_in_open(client):
        return PortalAccess(is_ended=True)
    return PortalAccess(client=client, user=user)


def _is_sign_in_current(client: Client) -> bool:
    """The sign-in was made to this client (each has a key of its own), was not ended since, and time is not up."""
    if not client.portal_session_key or session.get(_SESSION_KEY) != client.portal_session_key:
        return False
    max_hours = current_app.config["CLIENT_PORTAL_SESSION_MAX_HOURS"]
    if not max_hours:
        return True
    since = session.get(_SESSION_SINCE)
    return isinstance(since, int) and time.time() - since < max_hours * 3600


def _is_way_in_open(client: Client) -> bool:
    """The person is still one of this client's, by the same access; without a person: passwords are accepted."""
    if not is_person_signed_in():
        return client_passwords_allowed()
    # Asked of the database session each time, which knows about a removal. It forgets a record that nobody holds, so
    # g holds it: a page asks several times, and only the first one needs a query
    person = g.portal_person = db.session.get(ClientPortalPerson, session[_SESSION_PERSON])
    return (
        client_sso_enabled()
        and person is not None
        and person.client_id == client.id
        and person.portal_session_key == session.get(_SESSION_PERSON_KEY)
    )


def _record_sign_in(client: Client) -> None:
    session[_SESSION_KEY] = client.portal_session_key
    session[_SESSION_SINCE] = int(time.time())
    session.permanent = True


def record_user_sign_in(_app: Any, user: User, **_kwargs: Any) -> None:
    """Receiver of Flask-Login's ``user_logged_in``. It is not sent when a "remember me" cookie restores a login."""
    if user.portal_only and user.client is not None:
        _record_sign_in(user.client)


def sign_in_user(user: User) -> None:
    """Sign a user in and remember staff. A portal-only user is not remembered: the portal needs a sign-in record."""
    # In place of whoever was signed in to this browser
    for name in ("client_portal_id", _SESSION_PERSON, _SESSION_PERSON_KEY):
        session.pop(name, None)
    if user.portal_only:
        logout_user()  # also drops the "remember me" cookie of a staff user
    login_user(user, remember=not user.portal_only)


def start_native_portal_session(client: Client, person: Optional[ClientPortalPerson] = None) -> None:
    """Sign a client in without a user account, in place of whoever was signed in to this browser.

    ``person``: who signed in through OIDC. The sign-in lasts only as long as this person may open the portal.
    """
    end_portal_sign_in()
    session["client_portal_id"] = client.id
    if person is not None:
        session[_SESSION_PERSON] = person.id
        session[_SESSION_PERSON_KEY] = person.portal_session_key
    _record_sign_in(client)


def end_portal_sign_in() -> None:
    """Sign this browser out, "remember me" cookie included."""
    logout_user()
    # One by one: session.clear() would also drop the note to delete the "remember me" cookie
    names = ("_user_id", "user_id", "client_portal_id", "oidc_id_token_key")
    for name in (*names, _SESSION_KEY, _SESSION_SINCE, _SESSION_PERSON, _SESSION_PERSON_KEY):
        session.pop(name, None)


def refuse_portal_access(access: PortalAccess) -> Response:
    """Send the browser to the sign-in page without saying why the portal is closed."""
    if access.ends_sign_in:
        end_portal_sign_in()
    flash(_("Access is closed.") if access.is_closed else _("Please sign in again."), "error")
    return redirect(url_for("client_portal.login"))


def enforce_portal_access() -> Optional[Response]:
    """Before each request: a sign-in to a portal that is closed or over ends here, whatever page is asked for."""
    if request.endpoint in _UNCHECKED_ENDPOINTS:
        return None
    access = resolve_portal_access()
    if not access.ends_sign_in:
        return None
    if request.endpoint in _PUBLIC_ENDPOINTS:
        end_portal_sign_in()
        return None
    return refuse_portal_access(access)


def get_active_native_client_portal_id() -> Optional[int]:
    """Return session client_portal_id when it refers to a client whose portal this browser may open."""
    if not session.get("client_portal_id"):
        return None
    client = resolve_portal_access().client
    return client.id if client else None


def person_room(person: ClientPortalPerson) -> str:
    """Socket.IO room of one person: another access, or another sign-in after all were ended, has another room."""
    return f"client_portal_{person.client.portal_session_key}_{person.portal_session_key}"


def is_person_signed_in() -> bool:
    """Whether the sign-in of this browser to the portal was made through OIDC. Says nothing about access."""
    return bool(session.get(_SESSION_PERSON))


def signed_in_person_room() -> Optional[str]:
    """The room of the person who has the portal open in this browser; None without a person or access."""
    if not is_person_signed_in() or resolve_portal_access().client is None:
        return None
    return person_room(db.session.get(ClientPortalPerson, session[_SESSION_PERSON]))


def is_native_client_portal_endpoint_allowed(endpoint: str | None, path: str | None) -> bool:
    """Whether a native client portal session may access this route without redirect."""
    endpoint = endpoint or ""
    path = path or ""

    if endpoint.startswith("client_portal."):
        return True
    if endpoint in _NATIVE_CLIENT_ALLOWED_ENDPOINTS:
        return True
    if path.startswith("/static/") or path.startswith("/client-portal"):
        return True
    return False


def redirect_native_client_to_portal():
    """Redirect an authenticated native client session to the portal dashboard."""
    return redirect(url_for("client_portal.dashboard"))


def should_redirect_native_client_portal_session() -> bool:
    """True when the current request should be kept inside the client portal UI."""
    if not get_active_native_client_portal_id():
        return False
    return not is_native_client_portal_endpoint_allowed(request.endpoint, request.path)
