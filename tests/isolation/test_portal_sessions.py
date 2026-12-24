"""Sign-ins to the portal end when its password changes or it closes, and they don't come back."""

from contextvars import Context
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from flask import render_template_string
from flask_login import encode_cookie
from freezegun import freeze_time

from app import db
from app.models import Client, Invoice, User

from .conftest import PASSWORD
from .markers import marker
from .test_portal_switch import BOTH_LOGINS, close, messages, save_card, save_user

pytestmark = [pytest.mark.integration, pytest.mark.routes, pytest.mark.security]

PAGE = "/client-portal/projects"


@pytest.fixture
def real_login(app, monkeypatch):
    """Without the test mode, in which the app signs a user in by itself when it finds an id in the session."""
    monkeypatch.setitem(app.config, "TESTING", False)
    done = SimpleNamespace(is_setup_complete=lambda: True)
    monkeypatch.setattr("app.utils.installation.get_installation_config", lambda: done)
    monkeypatch.setitem(app.config, "SESSION_COOKIE_SECURE", False)
    monkeypatch.setitem(app.config, "REMEMBER_COOKIE_SECURE", False)


def is_open(browser):
    """Whether the portal opens; a refusal is always a redirect to its sign-in page."""
    response = browser.get(PAGE)
    assert response.status_code == 200 or response.location.partition("?")[0] == "/client-portal/login"
    return response.status_code == 200


def alfa_user():
    return User.query.filter_by(username="alfa-user").one()


def end_sessions(staff, client):
    return staff.post(f"/clients/{client.id}/end-portal-sessions")


# What ends a sign-in


@BOTH_LOGINS
@pytest.mark.parametrize("way", ["card", "archive", "bulk"])
def test_reopen_needs_new_login(alfa, portal_as, staff, mode, way):
    """The old browser asked for nothing while the portal was closed."""
    browser = portal_as("ALFA", mode)
    assert is_open(browser)
    if way == "card":
        save_card(staff, alfa, portal_enabled=None)
        save_card(staff, alfa, portal_enabled="on")
    elif way == "archive":
        staff.post(f"/clients/{alfa.id}/archive")
        staff.post(f"/clients/{alfa.id}/activate")
    else:
        for status in ("inactive", "active"):
            staff.post("/clients/bulk-status-change", data={"client_ids[]": [alfa.id], "new_status": status})
    db.session.expire_all()
    assert alfa.portal_open
    assert not is_open(browser)


@BOTH_LOGINS
@pytest.mark.parametrize("event", ["button", "portal_password", "user_password"])
def test_button_or_new_password_ends_all_sessions(alfa, portal_as, staff, authenticated_client, mode, event):
    browser, beta = portal_as("ALFA", mode), portal_as("BETA", mode)
    browser.get("/client-portal/dashboard")  # show and drop the greeting
    if event == "button":
        for stranger in (authenticated_client, beta):  # neither may edit this client
            assert end_sessions(stranger, alfa).status_code in (302, 403)
        assert is_open(browser)
        assert end_sessions(staff, alfa).status_code == 302
    elif event == "portal_password":
        save_card(staff, alfa, portal_password="new-password")
    else:
        alfa_user().set_password("new-password")
        db.session.commit()
    assert messages(browser.get(PAGE, follow_redirects=True)) == ["Please sign in again."]
    assert is_open(beta)
    if event == "button":
        assert is_open(portal_as("ALFA", mode))


@pytest.mark.parametrize("event", ["password_change", "close", "button"])
def test_old_setup_link_dies(app, alfa, staff, event):
    link = f"/client-portal/set-password?token={alfa.generate_password_setup_token()}"
    db.session.commit()
    assert app.test_client().get(link).status_code == 200
    if event == "close":
        save_card(staff, alfa, portal_enabled=None)
        save_card(staff, alfa, portal_enabled="on")
    elif event == "button":
        end_sessions(staff, alfa)
    else:
        save_card(staff, alfa, portal_password="new-password")
    form = {"password": "from-old-letter", "password_confirm": "from-old-letter"}
    assert app.test_client().post(link, data=form).location == "/client-portal/login"
    db.session.expire_all()
    assert not alfa.check_portal_password("from-old-letter")


@pytest.mark.parametrize("saves", [1, 2])
@pytest.mark.parametrize("cookie", ["session", "remember"])
def test_moved_user_needs_new_login(world, portal_as, staff, real_login, saves, cookie):
    browser, mover = portal_as("ALFA", "user"), alfa_user()
    beta_people = [portal_as("BETA", "native"), portal_as("BETA", "user")]
    if saves == 2:
        save_user(staff, mover, client_id="")
    save_user(staff, mover, client_portal_enabled="on", portal_only="on", client_id=str(world["BETA"].client_id))
    if cookie == "remember":  # one from before the update: the app gives none to portal users
        browser.delete_cookie("session")
        browser.set_cookie("remember_token", encode_cookie(str(mover.id)))
    assert not is_open(browser)
    assert [is_open(other) for other in beta_people] == [True, True]
    page = portal_as("ALFA", "user").get(PAGE).text  # the same user, now of the other client
    assert marker("BETA", "project") in page and "ZZALFA" not in page


@BOTH_LOGINS
@pytest.mark.parametrize("event, url", [("closed", "/change-password"), ("ended", "/api/projects")])
def test_first_request_after_the_end_may_be_any_page(alfa, portal_as, real_login, mode, event, url):
    browser = portal_as("ALFA", mode)
    if event == "closed":
        close(alfa)
    else:
        alfa.end_portal_sessions()
        db.session.commit()
    response = browser.get(url)
    assert (response.status_code, response.location) == (302, "/client-portal/login")


@pytest.mark.parametrize("url", ["/login", "/forgot-password", "/reset-password/no-such-token", "/login/oidc"])
def test_ended_session_does_not_block_pages_around_the_sign_in(alfa, portal_as, real_login, url):
    browser = portal_as("ALFA", "user")
    alfa.end_portal_sessions()
    db.session.commit()
    assert browser.get(url).location != "/client-portal/login"


@pytest.mark.parametrize("forced", [False, True])
def test_who_changes_their_own_password_stays_signed_in(app, portal_as, real_login, forced):
    others = [portal_as("ALFA", "user"), portal_as("ALFA", "native")]
    user, browser = alfa_user(), app.test_client()
    user.password_change_required = forced
    db.session.commit()
    response = browser.post("/login", data={"username": user.username, "password": PASSWORD})
    assert (response.location == "/change-password") == forced
    form = {"current_password": PASSWORD, "new_password": "new-password", "confirm_password": "new-password"}
    assert browser.post("/change-password", data=form).status_code == 302
    assert [is_open(each) for each in (browser, *others)] == [True, False, False]


# How long a sign-in lasts


@pytest.mark.parametrize("way", ["form", "oidc"])
def test_portal_user_is_not_remembered(app, portal_as, real_login, monkeypatch, way):
    if way == "form":
        browser = portal_as("ALFA", "user")
    else:
        monkeypatch.setitem(app.config, "AUTH_METHOD", "oidc")
        claims = {"iss": "https://idp.example.com", "sub": "1", "email": "alfa-user@example.com"}
        provider = MagicMock()
        provider.authorize_access_token.return_value = {"id_token": "token", "userinfo": claims}
        provider.userinfo.return_value = provider.parse_id_token.return_value = claims
        monkeypatch.setattr("app.routes.auth.oauth.create_client", lambda name: provider)
        browser = app.test_client()
        browser.get("/auth/oidc/callback")
    assert is_open(browser)
    assert browser.get_cookie("remember_token") is None


@BOTH_LOGINS
@pytest.mark.parametrize("max_hours", [0, 24])
def test_session_length(app, portal_as, real_login, monkeypatch, mode, max_hours):
    monkeypatch.setitem(app.config, "CLIENT_PORTAL_SESSION_MAX_HOURS", max_hours)
    with freeze_time("2026-12-01 08:00:00") as clock:
        browser = portal_as("ALFA", mode)
        clock.tick(timedelta(hours=20))
        assert is_open(browser)
        clock.tick(timedelta(hours=20))
        assert is_open(browser) == (max_hours == 0)
        clock.tick(timedelta(hours=25))  # PERMANENT_SESSION_LIFETIME without a visit
        assert not is_open(browser)


# What the manager sees


def test_password_change_warns_about_old_invoice_email(world, alfa, staff):
    old = "old-contact@example.com"
    for status, invoice_id in world["ALFA"].invoice_ids.items():
        db.session.get(Invoice, invoice_id).client_email = alfa.email if status == "issued" else old
    db.session.commit()
    save_card(staff, alfa, portal_password="new-password")
    assert f"2 open invoices still use {old}" in staff.get(f"/clients/{alfa.id}").text


def test_email_made_by_a_scheduled_job_keeps_its_unsaved_changes(app):
    """There is no request then, so nobody is signed in: asking for the client must not undo the work of the job"""

    def job():
        with app.app_context():
            db.session.add(Client(name="Not saved yet"))
            db.session.flush()
            text = render_template_string("{{ get_current_client() or 'nobody' }}")
            return text, Client.query.filter_by(name="Not saved yet").count()

    # The tests keep a request open; an empty context has none, like a job
    assert Context().run(job) == ("nobody", 1)
