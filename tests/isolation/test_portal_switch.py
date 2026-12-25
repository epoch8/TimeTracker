"""One switch closes the portal of a client, whatever the way to sign in."""

import re
from unittest.mock import patch

import pytest
from flask import url_for

from app import db
from app.models import Settings, User
from app.services.client_notification_service import ClientNotificationService

from .conftest import PASSWORD
from .markers import marker
from .portal_routes import CLIENT_PAGES, RECORD_PAGES

pytestmark = [pytest.mark.integration, pytest.mark.routes, pytest.mark.security]

BOTH_LOGINS = pytest.mark.parametrize("mode", ["native", "user"])
CLOSINGS = {"closed": {"portal_enabled": False}, "inactive": {"status": "inactive"}}
EACH_CLOSING = pytest.mark.parametrize("closing", sorted(CLOSINGS))


def close(client, closing="closed"):
    for name, value in CLOSINGS[closing].items():
        setattr(client, name, value)
    db.session.commit()


def messages(response):
    """The messages a page shows to the reader."""
    return re.findall(r'data-toast-message="([^"]*)"', response.text)


def save_card(staff, client, **changes):
    """Save the form of the client page, as it is filled in when the page opens, with some fields changed."""
    form = {"name": client.name, "email": client.email or "", "portal_username": client.portal_username or ""}
    if client.portal_enabled:
        form["portal_enabled"] = "on"
    form.update(changes)
    data = {name: value for name, value in form.items() if value is not None}
    response = staff.post(f"/clients/{client.id}/edit", data=data)
    db.session.expire_all()
    return response


def save_user(staff, user, **changes):
    form = {"username": user.username, "role": "user", "is_active": "on", "client_id": str(user.client_id or "")}
    form.update(changes)
    response = staff.post(f"/admin/users/{user.id}/edit", data=form, follow_redirects=True)
    db.session.expire_all()
    return response


# What a closed portal answers


@BOTH_LOGINS
@EACH_CLOSING
def test_closed_portal_shows_nothing(world, alfa, portal_as, mode, closing):
    urls = [url_for(endpoint, _external=False) for endpoint in sorted(CLIENT_PAGES)]
    for endpoint, route in RECORD_PAGES.items():
        urls += [url_for(endpoint, _external=False, **{route.argument: i}) for i in world["ALFA"].ids(route.record)]
    browser = portal_as("ALFA", mode)
    cookie = browser.get_cookie("session").value
    close(alfa, closing)
    for url in urls:
        browser.set_cookie("session", cookie)  # each page is the first one opened after the closing
        response = browser.get(url)
        assert (response.status_code, response.location) == (302, "/client-portal/login"), url
        assert marker("ALFA", "project") not in response.text, url
        assert marker("ALFA", "sent") not in response.text, url
    assert "Access is closed." in messages(browser.get("/client-portal/login"))


@EACH_CLOSING
def test_page_left_open_gets_no_news_of_a_closed_portal(world, alfa, closing):
    def shown_live():
        with patch("app.socketio.emit") as emit:
            ClientNotificationService().notify_invoice_paid(world["ALFA"].invoice_ids["sent"], alfa.id, 10.0)
        return [call.args[0] for call in emit.call_args_list if call.kwargs.get("room") == f"client_portal_{alfa.id}"]

    assert "client_notification" in shown_live()
    close(alfa, closing)
    assert shown_live() == []


@pytest.mark.parametrize("page", ["/client-portal/login", "/login"])
def test_sign_in_form_gives_one_answer_to_everybody(app, alfa, page):
    """The form doesn't tell which logins exist or are closed."""

    def answer(username, password):
        response = app.test_client().post(page, data={"username": username, "password": password})
        assert response.status_code == 200
        return messages(response)

    Settings.get_settings().allow_self_register = False
    db.session.commit()
    beta_wrong_password = answer("beta-portal", "wrong-password")
    close(alfa)
    unknown_name = answer("nobody", PASSWORD)
    assert answer("alfa-portal", PASSWORD) in (beta_wrong_password, unknown_name)
    if page == "/client-portal/login":
        assert unknown_name == beta_wrong_password
        assert "If your access was closed, contact your manager." in beta_wrong_password


@EACH_CLOSING
def test_portal_api_follows_the_switch(alfa, api_as, closing):
    api = api_as("ALFA")
    assert api.get("/api/v1/portal/projects").status_code == 200
    close(alfa, closing)
    response = api.get("/api/v1/portal/projects")
    assert response.status_code == 403
    assert "ZZALFA" not in response.text


def test_failed_access_check_keeps_the_portal_closed(app, portal_as, monkeypatch):
    browser = portal_as("ALFA", "native")

    def fail(client):
        raise RuntimeError("no answer")

    monkeypatch.setattr("app.utils.client_portal_session._is_sign_in_current", fail)
    monkeypatch.setitem(app.config, "PROPAGATE_EXCEPTIONS", False)
    for url in ("/client-portal/projects", "/client-portal/invoices"):
        response = browser.get(url)
        assert response.status_code == 500, url
        assert marker("ALFA", "project") not in response.text, url
        assert marker("ALFA", "sent") not in response.text, url


def test_staff_viewer_loses_only_portal(alfa, portal_as, admin_user):
    staff = portal_as("ALFA", "native")  # signs in to the app over an open portal of the client
    staff.post("/login", data={"username": admin_user.username, "password": PASSWORD})
    admin_user.client_id, admin_user.client_portal_enabled = alfa.id, True
    db.session.commit()
    alfa.end_portal_sessions()
    db.session.commit()
    assert staff.get("/client-portal/projects").status_code == 200
    close(alfa)
    response = staff.get("/client-portal/projects")
    assert (response.status_code, response.location) == (302, "/client-portal/login")
    assert staff.get("/tasks").status_code == 200


# The client page and the user form


@pytest.mark.parametrize(
    "changes",
    [
        {"portal_username": "BETA-Portal"},  # of another client, in other letters
        {"portal_username": "STAFF"},
        {"portal_password": "1234567"},
        {"portal_username": "", "portal_password": "new-password"},
    ],
)
def test_card_refuses(alfa, staff, admin_user, changes):
    if changes.get("portal_username") == "STAFF":
        changes = {"portal_username": admin_user.username.upper()}
    assert save_card(staff, alfa, **changes).status_code == 200
    assert (alfa.portal_username, alfa.check_portal_password(PASSWORD)) == ("alfa-portal", True)
    # Closing the portal is never refused
    assert save_card(staff, alfa, portal_enabled=None, **changes).status_code == 302
    assert alfa.portal_enabled is False


def test_card_closes_and_opens_the_portal(app, alfa, staff, portal_as):
    assert save_card(staff, alfa, portal_enabled=None).status_code == 302
    assert (alfa.portal_enabled, alfa.portal_username, alfa.portal_password_hash) == (False, "alfa-portal", None)

    assert save_card(staff, alfa, portal_enabled="on").status_code == 302

    def sign_in(password):
        data = {"username": "alfa-portal", "password": password}
        return app.test_client().post("/client-portal/login", data=data).status_code

    assert sign_in(PASSWORD) == 200
    assert save_card(staff, alfa, portal_password="new-password").status_code == 302
    assert (sign_in(PASSWORD), sign_in("new-password")) == (200, 302)

    # Open without a login of its own: for a client that comes in with a user account
    hint = "Nobody can sign in to this portal yet"
    save_card(staff, alfa, portal_username="")
    assert (alfa.portal_open, alfa.portal_username, alfa.portal_password_hash) == (True, None, None)
    assert portal_as("ALFA", "user").get("/client-portal/projects").status_code == 200
    assert hint not in staff.get(f"/clients/{alfa.id}").text
    User.query.filter_by(username="alfa-user").one().is_active = False
    db.session.commit()
    save_card(staff, alfa)
    assert hint in staff.get(f"/clients/{alfa.id}").text


def test_staff_username_of_a_portal_is_refused(alfa, staff, user):
    alfa.portal_username = "Alfa-Portal"
    db.session.commit()
    name = user.username
    response = staff.post("/admin/users/create", data={"username": "alfa-portal", "role": "user"})
    assert response.status_code == 200
    assert User.query.filter_by(username="alfa-portal").count() == 0
    assert "belongs to a client portal" in save_user(staff, user, username="alfa-portal").text
    assert user.username == name


def test_user_form_never_opens_client_portal(alfa, staff, user):
    warning = f"The portal of {alfa.name} is closed. Open it on the client page."
    close(alfa)
    form = {"client_portal_enabled": "on", "client_id": str(alfa.id)}
    assert warning in save_user(staff, user, **form).text
    assert (user.client_id, user.client_portal_enabled, alfa.portal_enabled) == (alfa.id, True, False)
    alfa.portal_enabled = True
    db.session.commit()
    assert warning not in save_user(staff, user, **form).text
