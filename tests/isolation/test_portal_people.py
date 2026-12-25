"""People of a client sign in to its portal through OIDC once they are given access, and nobody else gets in."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import g, request, session

from app import db
from app.config import Config
from app.models import Client, ClientPortalPerson, Settings, User
from app.repositories import ClientPortalPersonRepository
from app.services.client_notification_service import ClientNotificationService

from .conftest import PASSWORD
from .markers import foreign_markers, marker
from .test_portal_switch import close, messages, save_card

pytestmark = [pytest.mark.integration, pytest.mark.routes, pytest.mark.security]

ISSUER = "https://idp.example.com"
STAFF = ["Office"]
PAGE = "/client-portal/projects"
WAITING = "/clients/waiting-for-access"
REFUSAL = "Your access is not set up yet. Please contact your manager."


@pytest.fixture
def sso(app, world, staff, monkeypatch):
    """An installation where clients sign in through OIDC only; ``sso.sign_in(**claims)`` is one visit of a person.

    ``staff`` comes first: its browser signs in with a password, which is not possible here any more.
    """
    Settings.get_settings().allow_self_register = True
    db.session.commit()
    settings = {"AUTH_METHOD": "oidc", "OIDC_CLIENT_PORTAL_ENABLED": True, "OIDC_STAFF_GROUPS": STAFF}
    for name, value in settings.items():
        monkeypatch.setitem(app.config, name, value)
    provider = MagicMock()
    provider.load_server_metadata.return_value = {"end_session_endpoint": f"{ISSUER}/end"}
    provider.userinfo.return_value = {}
    monkeypatch.setattr("app.routes.auth.oauth.create_client", lambda name: provider)

    def sign_in(browser=None, **claims):
        claims = {"iss": ISSUER, "sub": "person-1", "preferred_username": "pat", **claims}
        provider.authorize_access_token.return_value = {"id_token": "signed-token", "userinfo": claims}
        browser = browser or app.test_client()
        return browser, browser.get("/auth/oidc/callback")

    return SimpleNamespace(sign_in=sign_in, provider=provider)


def add_user(username, linked=True, **fields):
    """A user account, already used with single sign-on when ``linked``."""
    user = User(username=username, role="user")
    if linked:
        user.auth_provider, user.oidc_issuer, user.oidc_sub = "oidc", ISSUER, "person-1"
    for name, value in fields.items():
        setattr(user, name, value)
    db.session.add(user)
    db.session.commit()
    return user


def add_person(client=None, subject="person-1", **fields):
    """Somebody who has signed in before: a person of the client, or waiting for access."""
    person = ClientPortalPerson(issuer=ISSUER, subject=subject, client_id=client and client.id, **fields)
    db.session.add(person)
    db.session.commit()
    return person


def waiting():
    """Subjects of the people who wait for access."""
    db.session.expire_all()
    return sorted(person.subject for person in ClientPortalPerson.query.filter_by(client_id=None))


def assert_refused(browser, response, users):
    """The neutral page and nothing else: no session, no new user, no way round through the sign-in page."""
    assert (response.status_code, response.location) == (403, None)
    assert REFUSAL in response.text
    with browser.session_transaction() as saved:
        assert not {"_user_id", "client_portal_id"} & set(saved)
    assert User.query.count() == users


# Who gets where


def test_person_waits_and_then_opens_only_own_portal(world, sso, alfa, staff):
    """The whole way: the first visit, the administrator, the second visit."""
    users = User.query.count()
    claims = {"email": "Pat@Example.com", "name": "<b>Pat</b> " + "x" * 300}
    for _ in range(2):  # a second visit adds nothing to the list
        assert_refused(*sso.sign_in(**claims), users)
    page = staff.get(WAITING).text
    assert page.count("pat@example.com</") == 1
    assert "&lt;b&gt;Pat" in page and "<b>Pat" not in page

    person = ClientPortalPerson.query.one()
    assert staff.post(f"{WAITING}/{person.id}/give", data={"client_id": alfa.id}).location == WAITING
    assert "pat@example.com</" not in staff.get(WAITING).text
    assert "pat@example.com" in staff.get(f"/clients/{alfa.id}/edit").text

    browser, response = sso.sign_in(email="new@example.com")
    assert (response.status_code, response.location) == (302, "/client-portal/dashboard")
    page = browser.get(PAGE).text
    assert marker("ALFA", "project") in page and not foreign_markers(page, "ALFA")
    assert browser.get(f"/client-portal/invoices/{world['BETA'].invoice_ids['sent']}").status_code == 404
    assert browser.get("/tasks").location == "/client-portal/dashboard"
    assert User.query.count() == users
    assert browser.get_cookie("remember_token") is None
    db.session.expire_all()
    assert (person.email, person.granted_by) == ("new@example.com", User.query.filter_by(username="admin").one().id)

    sso.sign_in(sub="person-2", email=f"pat@{'a' * 200}.example.com")  # cut short it would show another domain
    assert ClientPortalPerson.query.filter_by(subject="person-2").one().email is None


@pytest.mark.parametrize("closing", ["closed", "inactive"])
def test_closed_portal_refuses_and_keeps_its_people(sso, alfa, closing):
    add_person(alfa)
    browser = sso.sign_in()[0]
    assert browser.get(PAGE).status_code == 200
    close(alfa, closing)
    assert browser.get(PAGE).status_code == 302
    assert_refused(*sso.sign_in(), User.query.count())
    assert waiting() == []
    alfa.portal_enabled, alfa.status = True, "active"
    db.session.commit()
    assert browser.get(PAGE).status_code == 302  # the old sign-in stays over
    assert sso.sign_in()[1].location == "/client-portal/dashboard"


@pytest.mark.parametrize(
    "account, is_person, groups, expected, waits",
    [
        ({}, False, [], "/dashboard", False),
        ({}, True, STAFF, "/dashboard", False),
        ({}, True, [], None, False),
        ({"is_active": False}, False, STAFF, None, False),
        ({"is_active": False}, True, [], None, False),
        ({"portal_only": True}, True, [], "/client-portal/dashboard", False),
        ({"portal_only": True}, False, [], None, True),
        ({"portal_only": True}, False, STAFF, None, False),
    ],
)
def test_person_with_a_user_account(sso, alfa, account, is_person, groups, expected, waits):
    add_user("pat", **account)
    if is_person:
        add_person(alfa)
    users = User.query.count()
    browser, response = sso.sign_in(groups=groups)
    if expected is None:
        assert_refused(browser, response, users)
    else:
        assert (response.status_code, response.location) == (302, expected)
        with browser.session_transaction() as saved:
            assert ("client_portal_id" in saved) == (expected != "/dashboard")
    assert waiting() == ["person-1"] * waits


@pytest.mark.parametrize(
    "groups, configured, registration, prepared, portal, enters",
    [
        (STAFF, STAFF, True, False, True, True),
        (STAFF, STAFF, False, True, True, True),
        (STAFF, STAFF, False, False, True, False),
        (["Other"], STAFF, True, False, True, False),
        (STAFF, [], True, False, True, False),
        ([], STAFF, False, True, True, False),
        # The staff groups count without clients in OIDC too
        (STAFF, STAFF, True, False, False, True),
        (["Other"], STAFF, True, False, False, False),
    ],
)
def test_first_sign_in_of_staff_needs_the_group(
    app, sso, monkeypatch, groups, configured, registration, prepared, portal, enters
):
    monkeypatch.setitem(app.config, "OIDC_STAFF_GROUPS", configured)
    monkeypatch.setitem(app.config, "OIDC_CLIENT_PORTAL_ENABLED", portal)
    Settings.get_settings().allow_self_register = registration
    db.session.commit()
    if prepared:  # the administrator has created the account beforehand
        add_user("pat", linked=False)
    if portal:
        add_person()  # came once already, before the provider had the group
    users = User.query.count()
    browser, response = sso.sign_in(groups=groups)
    if enters:
        assert response.location == "/dashboard"
        assert User.query.filter_by(oidc_issuer=ISSUER, oidc_sub="person-1").one().username == "pat"
    else:
        assert_refused(browser, response, users)
    assert bool(waiting()) == (portal and not set(groups) & set(configured))


@pytest.mark.parametrize("broken", ["find", "keep_latest_waiting", "userinfo"])
def test_failed_check_lets_nobody_in(sso, alfa, monkeypatch, broken):
    if broken != "keep_latest_waiting":  # runs for somebody new
        add_person(alfa)
    if broken != "userinfo":
        monkeypatch.setattr(ClientPortalPersonRepository, broken, MagicMock(side_effect=RuntimeError))
    else:  # it may be the place where the groups are
        sso.provider.userinfo.side_effect = RuntimeError("no answer")
    assert_refused(*sso.sign_in(), User.query.count())


def test_refusal_signs_out_and_access_works_in_the_same_browser(sso, alfa, staff):
    browser, response = sso.sign_in(staff)
    assert response.status_code == 403
    assert browser.get("/dashboard").status_code == 302
    ClientPortalPerson.query.update({"client_id": alfa.id})
    db.session.commit()
    assert sso.sign_in(browser)[1].location == "/client-portal/dashboard"
    assert browser.get(PAGE).status_code == 200


@pytest.mark.parametrize("target, expected", [("/client-portal/quotes", "/client-portal/quotes"), ("/tasks", None)])
def test_client_returns_only_to_the_portal(app, sso, alfa, target, expected):
    add_person(alfa)
    browser = app.test_client()
    with browser.session_transaction() as saved:
        saved["oidc_next"] = target
    assert sso.sign_in(browser)[1].location == (expected or "/client-portal/dashboard")


def test_list_of_waiting_people_has_a_limit_and_pages(sso, alfa, staff, monkeypatch):
    monkeypatch.setattr("app.services.client_sso_service.CLIENT_PORTAL_MAX_WAITING", 2)
    add_person(alfa, "with access")
    for number in range(4):
        sso.sign_in(sub=f"stranger-{number}")
    assert waiting() == ["stranger-2", "stranger-3"]
    assert ClientPortalPerson.query.filter_by(client_id=alfa.id).count() == 1

    for number in range(19):
        add_person(subject=f"later-{number}", email=f"later-{number}@example.com")
    oldest = ClientPortalPerson.query.filter_by(subject="stranger-2").one().id
    assert f"{WAITING}/{oldest}/dismiss?page=2" in staff.get(f"{WAITING}?page=2").text
    assert f"{WAITING}/{oldest}/" not in staff.get(WAITING).text
    page = staff.post(f"{WAITING}/{oldest}/dismiss?page=2", follow_redirects=True).text
    assert page.count("later-0@example.com</") == 1  # the second page is gone, and the first one opens


# Installations without the setting


@pytest.mark.parametrize("registration", [True, False])
def test_without_the_settings_sign_in_works_as_before(app, sso, monkeypatch, registration):
    monkeypatch.setitem(app.config, "OIDC_CLIENT_PORTAL_ENABLED", False)
    monkeypatch.setitem(app.config, "OIDC_STAFF_GROUPS", [])
    Settings.get_settings().allow_self_register = registration
    db.session.commit()
    assert sso.sign_in()[1].location == ("/dashboard" if registration else "/login")
    assert User.query.filter_by(username="pat").count() == registration
    assert ClientPortalPerson.query.count() == 0


@pytest.mark.parametrize("who, enters", [("user", True), ("person", False), ("waiting", False), ("stranger", False)])
def test_lost_setting_makes_no_staff_of_clients(app, sso, alfa, monkeypatch, who, enters):
    """Clients have people, but the setting is empty: only people who already have a user account come in."""
    monkeypatch.setitem(app.config, "OIDC_CLIENT_PORTAL_ENABLED", False)
    monkeypatch.setitem(app.config, "OIDC_STAFF_GROUPS", [])
    if who == "user":
        add_user("pat")
    if who == "waiting":
        add_person()
    else:
        add_person(alfa, "person-1" if who == "person" else "somebody else")
    users = User.query.count()
    browser, response = sso.sign_in()
    if enters:
        assert response.location == "/dashboard"
    else:
        assert_refused(browser, response, users)


@pytest.mark.parametrize("setting, value", [("OIDC_CLIENT_PORTAL_ENABLED", False), ("AUTH_METHOD", "local")])
def test_open_portal_ends_when_clients_no_longer_use_oidc(app, sso, alfa, monkeypatch, setting, value):
    add_person(alfa)
    browser = sso.sign_in()[0]
    room = live_room(app, browser)
    monkeypatch.setitem(app.config, setting, value)
    assert room not in rooms_told(alfa) and live_room(app, browser) is None
    assert browser.get(PAGE).location == "/client-portal/login"


# Passwords


def test_passwords_are_closed_when_clients_use_only_oidc(app, sso, alfa, staff, monkeypatch):
    monkeypatch.setitem(app.config, "AUTH_METHOD", "both")
    browser = app.test_client()
    login = {"username": "alfa-portal", "password": PASSWORD}
    assert browser.post("/client-portal/login", data=login).location == "/client-portal/dashboard"
    link = f"/client-portal/set-password?token={alfa.generate_password_setup_token()}"
    db.session.commit()
    assert app.test_client().get(link).status_code == 200

    monkeypatch.setitem(app.config, "AUTH_METHOD", "oidc")
    assert browser.get(PAGE).location == "/client-portal/login"  # the sign-in from before has ended
    assert browser.post("/client-portal/login", data=login).location == "/client-portal/login"
    form = {"password": "new-password", "password_confirm": "new-password"}
    assert app.test_client().post(link, data=form).location == "/client-portal/login"
    letter = staff.post(f"/clients/{alfa.id}/send-portal-password-email")
    assert letter.location == f"/clients/{alfa.id}/edit"
    save_card(staff, alfa, portal_username="other", portal_password="new-password")
    assert (alfa.portal_username, alfa.check_portal_password(PASSWORD)) == ("alfa-portal", True)
    assert alfa.verify_password_setup_token(link.partition("=")[2])  # not replaced by a new letter


def test_passwords_stay_when_clients_do_not_use_oidc(app, sso, portal_as, monkeypatch):
    monkeypatch.setitem(app.config, "OIDC_CLIENT_PORTAL_ENABLED", False)  # staff still sign in through OIDC only
    assert portal_as("ALFA", "native").get(PAGE).status_code == 200
    assert "/login/oidc" not in app.test_client().get("/client-portal/login").text


@pytest.mark.parametrize("method, has_form", [("oidc", False), ("both", True)])
def test_portal_page_leads_to_single_sign_on(app, sso, monkeypatch, method, has_form):
    """The link starts at the address the provider returns to, also from a client's own domain."""
    monkeypatch.setitem(app.config, "AUTH_METHOD", method)
    monkeypatch.setitem(app.config, "OIDC_REDIRECT_URI", "https://time.example.com/auth/oidc/callback")
    page = app.test_client().get("/client-portal/quotes", follow_redirects=True).text
    assert 'href="https://time.example.com/login/oidc?next=/client-portal/quotes"' in page
    page = app.test_client().get("/client-portal/login?next=/tasks").text
    assert 'href="https://time.example.com/login/oidc"' in page
    assert ('name="password"' in page) == has_form


# Signing out


@pytest.mark.parametrize(
    "state", ["signed_in", "token_lost", "refused", "refused_staff_groups_only", "refused_local_only", "local_only"]
)
def test_portal_sign_out_ends_the_session_of_the_provider(app, sso, alfa, monkeypatch, state):
    stays_local = state.endswith("local_only")
    if not stays_local:
        monkeypatch.setattr(Config, "OIDC_POST_LOGOUT_REDIRECT_URI", "https://time.example.com/")
    if state == "refused_staff_groups_only":
        monkeypatch.setitem(app.config, "OIDC_CLIENT_PORTAL_ENABLED", False)
    if not state.startswith("refused"):
        add_person(alfa)
    browser, page = sso.sign_in()
    if state.startswith("refused"):  # a link and not a form: the content security policy stops a form that leads away
        assert 'href="/client-portal/logout"' in page.text and "<form" not in page.text
        assert ("Sign out and use another account" in page.text) == (not stays_local)
    if state == "token_lost":
        monkeypatch.setattr("app.routes.auth.get_cache", lambda: MagicMock(get=lambda key: None))
    location = browser.get("/client-portal/logout").location
    if stays_local:
        assert location == "/client-portal/login"
    else:
        assert location.startswith(f"{ISSUER}/end")
        # A provider refuses a return address that comes without the token
        assert ("post_logout_redirect_uri" in location) == ("id_token_hint" in location) == (state != "token_lost")
    assert browser.get(PAGE).status_code == 302


# The screens


def live_room(app, browser):
    """The Socket.IO room that a page open in this browser joins, None when the connection is refused."""
    from app.routes.api import api_legacy_module as api

    with browser.session_transaction() as saved:
        cookie = dict(saved)
    with app.test_request_context(), patch.object(api, "join_room") as join_room:
        g.pop("_login_user", None)  # the last browser of the test
        session.update(cookie)
        request.sid = "page"  # set by Socket.IO
        if not api.handle_connect():
            return None
        api.handle_join_client_room({})
        return join_room.call_args.args[0]


def rooms_told(client):
    """The rooms that hear about a new notification of this client."""
    with patch("app.socketio.emit") as emit:
        ClientNotificationService().notify_invoice_paid(client.invoices[0].id, client.id, 10.0)
    return {call.kwargs["room"] for call in emit.call_args_list}


@pytest.mark.parametrize("ended_by", ["removal", "removal and new access"])
def test_removed_person_is_out_at_once_and_the_others_stay(app, world, sso, alfa, staff, plain_pdf, ended_by):
    add_person(alfa, "colleague")
    person = add_person(alfa)  # the last one: SQLite gives its ID to the next person
    browser, other = sso.sign_in()[0], sso.sign_in(sub="colleague")[0]
    pdf = f"/client-portal/invoices/{world['ALFA'].invoice_ids['sent']}/pdf"
    assert (browser.get(pdf).status_code, other.get(pdf).status_code) == (200, 200)
    room, other_room = live_room(app, browser), live_room(app, other)
    assert rooms_told(alfa) == {f"client_portal_{alfa.id}", room, other_room}

    for client in (world["BETA"].client_id, alfa.id):  # a person is removed only from the own client
        staff.post(f"/clients/{client}/portal-people/{person.id}/remove")
        db.session.expire_all()
        assert ClientPortalPerson.query.filter_by(client_id=alfa.id).count() == (2 if client != alfa.id else 1)
    if ended_by == "removal and new access":
        person_id = add_person().id
        staff.post(f"{WAITING}/{person_id}/give", data={"client_id": alfa.id})
        db.session.expire_all()
        assert db.session.get(ClientPortalPerson, person_id).client_id == alfa.id

    told = rooms_told(alfa)
    assert room not in told and other_room in told
    assert (live_room(app, browser), live_room(app, other)) == (None, other_room)
    assert browser.get(pdf).location == "/client-portal/login"
    assert (browser.get(PAGE).status_code, other.get(PAGE).status_code) == (302, 200)


def test_user_who_signs_in_with_a_form_takes_the_place_of_a_person(app, world, sso, alfa, monkeypatch):
    """The form was open in another tab: the pages and the live events are of the same client."""
    monkeypatch.setitem(app.config, "AUTH_METHOD", "both")
    add_person(alfa)
    browser = sso.sign_in()[0]
    browser.post("/login", data={"username": "beta-user", "password": PASSWORD})
    assert marker("BETA", "project") in browser.get(PAGE).text
    assert live_room(app, browser) == f"client_portal_{world['BETA'].client_id}"


def test_only_those_who_edit_a_client_decide_about_its_people(app, authenticated_client, user, sso, world, alfa):
    from app.models import Permission, Role

    person, waits = add_person(alfa), add_person(subject="waits", email="pat@example.com")
    give = f"{WAITING}/{waits.id}/give", {"client_id": alfa.id}
    actions = [
        give,
        (f"{WAITING}/{waits.id}/dismiss", {}),
        (f"/clients/{alfa.id}/portal-people/{person.id}/remove", {}),
    ]
    client_browser = sso.sign_in()[0]
    for url, form in actions:
        assert authenticated_client.post(url, data=form).status_code in (302, 403)
        assert client_browser.post(url, data=form).location == "/client-portal/dashboard"
        assert app.test_client().post(url, data=form).location.startswith("/login")
    assert "pat@example.com" not in authenticated_client.get(WAITING, follow_redirects=True).text

    # Who edits only the clients they have created finds only these in the list, and no way to the others
    role = Role(name="own-clients")
    for name in ("view_own_clients", "edit_own_clients"):
        role.permissions.append(Permission.query.filter_by(name=name).first() or Permission(name=name))
    user = db.session.merge(user)
    user.roles = [role]
    db.session.get(Client, world["BETA"].client_id).created_by = user.id
    db.session.commit()
    page = authenticated_client.get(WAITING).text
    assert "pat@example.com" in page and marker("BETA", "client") in page and marker("ALFA", "client") not in page
    for url, form in (give, actions[2]):
        assert authenticated_client.post(url, data=form).status_code == 403
    assert waiting() == ["waits"] and ClientPortalPerson.query.filter_by(client_id=alfa.id).count() == 1


def test_access_is_given_once_and_only_to_an_open_portal(app, sso, world, alfa, staff, monkeypatch):
    person_id = add_person().id

    def press(button="give", client_id=alfa.id):
        response = staff.post(f"{WAITING}/{person_id}/{button}", data={"client_id": client_id}, follow_redirects=True)
        db.session.expire_all()
        return messages(response)[-1:]

    assert press(client_id="") == press(client_id="9" * 31) == ["Choose a client."]
    monkeypatch.setitem(app.config, "OIDC_CLIENT_PORTAL_ENABLED", False)
    assert press() == ["Clients cannot sign in through OIDC: OIDC_CLIENT_PORTAL_ENABLED is not set."]
    monkeypatch.setitem(app.config, "OIDC_CLIENT_PORTAL_ENABLED", True)
    close(alfa)
    assert press() == ["Client portal is not enabled for this client."]
    alfa.portal_enabled = True
    db.session.commit()
    assert waiting() == ["person-1"]

    press()
    gone = ["This person is not waiting any more: somebody else has given access or dismissed the request."]
    assert press(client_id=world["BETA"].client_id) == press("dismiss") == gone
    assert db.session.get(ClientPortalPerson, person_id).client_id == alfa.id

    person_id = add_person(subject="unknown person").id
    press("dismiss")
    assert waiting() == []
    add_person(subject="stranger")  # comes while the page with the dismissed person is still open
    assert press() == gone and waiting() == ["stranger"]
