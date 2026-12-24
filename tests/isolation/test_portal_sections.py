"""A section of the portal that is closed for a client is closed in every way it can be reached."""

import importlib.util
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from factories import ClientFactory
from flask import url_for

from app import db
from app.constants import CLIENT_PORTAL_SECTIONS
from app.models import Client, ClientNotification, TimeEntry
from app.models.client_notification import ClientNotificationPreferences
from app.models.client_portal_customization import ClientPortalCustomization
from app.models.client_time_approval import ClientTimeApproval
from app.services.client_approval_service import ClientApprovalService
from app.services.client_notification_service import ClientNotificationService
from app.services.client_visibility import PORTAL_ROUTES, time_view

from .markers import marker
from .portal_routes import API_PREFIX, CLIENT_PAGES
from .test_portal_switch import save_card

pytestmark = [pytest.mark.integration, pytest.mark.routes, pytest.mark.security]

ALL = set(CLIENT_PORTAL_SECTIONS)
# What a page would show of a closed section
RECORDS = {
    "projects": ("project", "comment", "activity", "notification"),
    "invoices": ("issued", "sent", "overdue", "paid"),
    "approvals": ("approval",),
    "issues": ("issue",),
    "prepayment": ("receipt",),
    "notifications": ("notification",),
    "messages": ("message",),
    "quotes": ("quote",),
    "activity": ("activity",),
}
WIDGETS = {"projects": "Projects", "invoices": "Recent Invoices", "time_entries": "Recent Time Entries"}


def choose(client, **choices):
    """Save choices as the client page does, e.g. ``show_quotes=False``."""
    customization = client.portal_customization or ClientPortalCustomization(client=client)
    for name, value in choices.items():
        assert hasattr(ClientPortalCustomization, name), name
        setattr(customization, name, value)
    db.session.add(customization)
    db.session.commit()


def routes_of(app, section, records):
    """Method and URL of every route of a section, for a client that has these records."""
    ids = {"invoice_id": records.invoice_ids["sent"], "attachment_id": 1}
    ids.update({f"{name}_id": getattr(records, f"{name}_id") for name in ("project", "quote", "issue", "approval")})
    ids["notification_id"] = records.notification_id
    for rule in app.url_map.iter_rules():
        if PORTAL_ROUTES.get(rule.endpoint) == section:
            url = url_for(rule.endpoint, _external=False, **{name: ids[name] for name in rule.arguments})
            for method in sorted(rule.methods & {"GET", "POST"}):
                yield method, url


def open_pages(closed=()):
    """URLs of the lists and forms of the portal that belong to other sections."""
    urls = [url_for(name, _external=False) for name in sorted(CLIENT_PAGES) if PORTAL_ROUTES[name] not in closed]
    return urls + ([] if "reports" in closed else ["/client-portal/reports?format=csv"])


def menu(browser):
    """Sections that the menu of the portal links to."""
    page = browser.get("/client-portal/dashboard").text
    links = set(re.findall(r'href="(/client-portal[^"?]*)"', "".join(re.findall(r"<nav.*?</nav>", page, re.S))))
    urls = {url_for(name, _external=False): PORTAL_ROUTES[name] for name in CLIENT_PAGES}
    return {urls[link] for link in links if urls.get(link)}


@pytest.mark.parametrize("section", CLIENT_PORTAL_SECTIONS)
def test_closed_section_is_closed_everywhere(app, world, alfa, portal_as, api_as, section):
    routes = list(routes_of(app, section, world["ALFA"]))
    # The hours name the project they were spent on, so they are closed together with the projects here
    closed = {section, "time_entries"} if section == "projects" else {section}
    browser, api = portal_as("ALFA", "native"), api_as("ALFA")
    layout = {"widget_ids": list(WIDGETS), "widget_order": list(WIDGETS)}  # saved while everything was open
    assert browser.post("/client-portal/dashboard/preferences", json=layout).status_code == 200
    choose(alfa, **{f"show_{name}": False for name in closed})
    dashboard = browser.get("/client-portal/dashboard").text
    assert {name for name, title in WIDGETS.items() if f">{title}</h2>" in dashboard} == set(WIDGETS) - closed

    for url in open_pages(closed):
        response = browser.get(url, follow_redirects=True)
        assert response.status_code == 200, url
        for method, closed_url in routes:
            assert method == "POST" or f'href="{closed_url}"' not in response.text, (url, closed_url)
        if section == "projects" and url == "/client-portal/approvals":
            continue  # a request for approval names the project the client is asked about
        for record in RECORDS.get(section, ()):
            # A whole word: the number of an "issued" invoice is not an issue
            assert not re.search(rf"{marker('ALFA', record)}\b", response.text), (url, record)

    for method, url in routes:
        status = 403 if url.startswith(API_PREFIX) else 404
        response = (api if status == 403 else browser).open(url, method=method, data={"body": "text", "title": "text"})
        assert response.status_code == status, (method, url)
        assert "ZZALFA" not in response.text.replace(marker("ALFA", "client"), ""), url


def test_closed_time_is_nowhere(world, alfa, portal_as):
    entry = TimeEntry.query.filter_by(project_id=world["ALFA"].project_id).one()
    entry.duration_seconds = int(7.25 * 3600)
    db.session.commit()
    browser = portal_as("ALFA", "native")
    pages = [url for url in open_pages({"time_entries"}) if url != "/client-portal/approvals"]
    assert "7.25" in "".join(browser.get(url, follow_redirects=True).text for url in pages)
    choose(alfa, show_time_entries=False)
    for url in pages:
        text = browser.get(url, follow_redirects=True).text
        assert "7.25" not in text and "7.2<" not in text and "Total Hours" not in text, url


def test_route_missing_in_the_map_is_refused(app, portal_as, api_as, monkeypatch):
    prefixes = ("/client-portal", API_PREFIX)
    assert {rule.endpoint for rule in app.url_map.iter_rules() if rule.rule.startswith(prefixes)} == set(PORTAL_ROUTES)
    monkeypatch.delitem(PORTAL_ROUTES, "client_portal.projects")
    monkeypatch.delitem(PORTAL_ROUTES, "api_v1_client_portal.portal_list_projects")
    assert portal_as("ALFA", "native").get("/client-portal/projects").status_code == 404
    assert api_as("ALFA").get(f"{API_PREFIX}/projects").status_code == 403


@pytest.mark.parametrize("default, opened", [(None, ALL), (("invoices",), {"invoices"})])
def test_default_applies_until_somebody_chooses(app, world, alfa, portal_as, staff, monkeypatch, default, opened):
    browser = portal_as("ALFA", "user")
    monkeypatch.setitem(app.config, "CLIENT_PORTAL_DEFAULT_SECTIONS", default)
    assert alfa.portal_issues_enabled is True  # every client has it, chosen or not
    assert menu(browser) == opened
    staff.get(f"/admin/clients/{alfa.id}/portal-customization")  # saves an empty record
    assert menu(browser) == opened
    choose(alfa, show_issues=True, show_invoices=False)
    assert menu(browser) == (opened | {"issues"}) - {"invoices"}
    assert browser.get("/client-portal/issues").status_code == 200
    choose(alfa, show_time_entries=True)
    monkeypatch.setitem(app.config, "CLIENT_PORTAL_DEFAULT_TIME_DETAIL", "summary")
    assert time_view(alfa) == "summary"


@pytest.mark.parametrize(
    "name, value, expected",
    [
        ("CLIENT_PORTAL_DEFAULT_SECTIONS", " invoices, Quotes ", ("invoices", "quotes")),
        ("CLIENT_PORTAL_DEFAULT_SECTIONS", "invoices,zzz", ValueError("unknown sections: zzz")),
        ("CLIENT_PORTAL_DEFAULT_SECTIONS", " , ", ValueError("names no section")),
        ("CLIENT_PORTAL_DEFAULT_TIME_DETAIL", "Summary", "summary"),
        ("CLIENT_PORTAL_DEFAULT_TIME_DETAIL", "full", ValueError("must be summary or detailed")),
    ],
)
def test_defaults_are_read_from_the_environment(app, monkeypatch, name, value, expected):
    """A typo stops the start instead of opening or closing something."""
    monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("config_read_again", Path(app.root_path) / "config.py")
    config = importlib.util.module_from_spec(spec)
    if isinstance(expected, ValueError):
        with pytest.raises(ValueError, match=f"{name}.*{expected}"):
            spec.loader.exec_module(config)
    else:
        spec.loader.exec_module(config)
        assert getattr(config.Config, name) == expected


def test_card_shows_and_saves_what_is_open(app, alfa, staff, portal_as, monkeypatch):
    monkeypatch.setitem(app.config, "CLIENT_PORTAL_DEFAULT_SECTIONS", ("invoices", "quotes"))
    browser = portal_as("ALFA", "native")
    card = staff.get(f"/clients/{alfa.id}/edit").text
    ticked = re.findall(r'name="portal_sections" value="(\w+)"[^>]*\bchecked\b', card)
    assert ticked == ["invoices", "quotes"]
    assert re.findall(r'<option value="(\w+)" selected', card)[0] == "invoices"  # hours: only in invoices

    save_card(staff, alfa)  # a form without the sections, for example of a script, changes nothing
    assert menu(browser) == {"invoices", "quotes"}
    save_card(staff, alfa, portal_sections=["invoices", "zzz"], portal_time="invoices")
    monkeypatch.setitem(app.config, "CLIENT_PORTAL_DEFAULT_SECTIONS", None)
    # Saved with the client, so a lost setting of the server opens nothing
    assert menu(browser) == {"invoices"}
    assert browser.get("/client-portal/projects").status_code == 404


@pytest.mark.parametrize(
    "choice, saved",
    [
        ("all", (True, None)),
        ("invoices", (False, None)),
        ("summary", (True, "summary")),
        ("detailed", (True, "detailed")),
    ],
)
def test_one_list_decides_about_the_hours(alfa, staff, choice, saved):
    save_card(staff, alfa, portal_sections=["projects"], portal_time=choice)
    customization = alfa.portal_customization
    assert (customization.show_time_entries, customization.time_detail) == saved


def test_client_with_a_saved_choice_can_be_deleted(world, staff):
    client = ClientFactory(name="Entered by mistake")
    client.portal_enabled = True
    db.session.commit()
    save_card(staff, client, portal_sections=["invoices"], portal_time="invoices")
    assert client.portal_customization.show_invoices is True
    staff.post(f"/clients/{client.id}/delete")
    db.session.expire_all()
    assert Client.query.filter_by(name="Entered by mistake").count() == 0


@pytest.mark.parametrize("is_json", [False, True])
def test_customization_page_keeps_closed_sections(alfa, staff, portal_as, is_json):
    choose(alfa, show_projects=False)
    url, browser = f"/admin/clients/{alfa.id}/portal-customization", portal_as("ALFA", "native")
    data = {"primary_color": "#112233"}
    assert staff.post(url, **({"json": data} if is_json else {"data": data})).status_code == (200 if is_json else 302)
    db.session.expire_all()
    assert alfa.portal_customization.primary_color == "#112233"
    assert menu(browser) == ALL - {"projects"}
    if is_json:
        staff.post(url, json={"show_quotes": False})
        assert menu(browser) == ALL - {"projects", "quotes"}


@pytest.mark.parametrize(
    "closed, told",
    [((), (1, 1, 1)), (("quotes",), (0, 0, 0)), (("notifications",), (1, 0, 1))],
)
def test_client_is_not_told_about_a_closed_section(world, alfa, closed, told):
    """Saved, shown at once in an open page, sent by email."""
    db.session.add(ClientNotificationPreferences(client_id=alfa.id))
    db.session.commit()
    choose(alfa, **{f"show_{name}": False for name in closed})
    service = ClientNotificationService()
    with (
        patch("app.services.client_notification_service.send_template_email") as send,
        patch("app.socketio.emit") as emit,
    ):
        service.notify_quote_available(world["ALFA"].quote_id, alfa.id)
    saved = ClientNotification.query.filter_by(client_id=alfa.id, type="quote_available").count()
    live = [call for call in emit.call_args_list if call.args[0] == "client_notification"]
    assert (saved, len(live), send.call_count) == told


def test_old_notices_and_new_requests_of_a_closed_section(world, alfa, portal_as, admin_user):
    browser = portal_as("ALFA", "native")
    assert ClientNotificationService().get_unread_count(alfa.id) == 1
    choose(alfa, show_projects=False, show_approvals=False)
    assert ClientNotificationService().get_unread_count(alfa.id) == 0
    assert marker("ALFA", "notification") not in browser.get("/client-portal/notifications").text

    approval = db.session.get(ClientTimeApproval, world["ALFA"].approval_id)
    entry_id = approval.time_entry_id
    db.session.delete(approval)
    db.session.commit()
    assert ClientApprovalService().request_approval(entry_id, admin_user.id)["error"] == "section_closed"
    assert ClientTimeApproval.query.filter_by(time_entry_id=entry_id).count() == 0
