"""A crawl of the client portal and of its API: every page of a client shows that client only."""

import pytest
from flask import url_for

from app import db
from app.models import ClientAttachment, ClientNotification, Comment, ProjectAttachment, Quote
from app.models.client_message import ClientMessage
from app.models.client_time_approval import ClientTimeApproval

from .markers import foreign_markers, marker
from .portal_routes import (
    ALL_API_ROUTES,
    ALL_ROUTES,
    API_CLIENT_ACTIONS,
    API_LISTS,
    API_PREFIX,
    API_RECORD_ACTIONS,
    API_RECORDS,
    CLIENT_PAGES,
    RECORD_ACTIONS,
    RECORD_PAGES,
)

pytestmark = [pytest.mark.integration, pytest.mark.routes, pytest.mark.security]

BOTH_LOGINS = pytest.mark.parametrize("mode", ["native", "user"])


def _record_urls(routes, records):
    """URL and expected answer to a foreigner, for each record of a client."""
    for endpoint, route in routes.items():
        for record_id in records.ids(route.record):
            yield url_for(endpoint, _external=False, **{route.argument: record_id}), route.foreign_status


def _stored(records):
    """What the database holds of the records a portal action can change."""
    owners = {
        Quote: Quote.client_id == records.client_id,
        ClientTimeApproval: ClientTimeApproval.client_id == records.client_id,
        ClientNotification: ClientNotification.client_id == records.client_id,
        ClientMessage: ClientMessage.client_id == records.client_id,
        Comment: Comment.project_id == records.project_id,
    }
    return [db.session.execute(db.select(model.__table__).where(owner)).all() for model, owner in owners.items()]


def test_every_portal_route_is_classified(app):
    routes = {
        rule.endpoint
        for rule in app.url_map.iter_rules()
        if rule.endpoint.startswith("client_portal.") or rule.rule.startswith(("/client-portal", API_PREFIX))
    }
    assert routes == ALL_ROUTES | ALL_API_ROUTES, "Add a new portal route to portal_routes.py"


@BOTH_LOGINS
def test_portal_shows_one_client(world, portal_as, plain_pdf, mode):
    browser = portal_as("ALFA", mode)
    urls = [url_for(endpoint, _external=False) for endpoint in sorted(CLIENT_PAGES)]
    urls += [url for url, _status in _record_urls(RECORD_PAGES, world["ALFA"])]
    urls += ["/client-portal/reports?format=csv", f"/client-portal/time-entries?project_id={world['BETA'].project_id}"]
    seen = ""
    for url in urls:
        response = browser.get(url, follow_redirects=True)
        assert response.status_code in (200, 404), url
        assert foreign_markers(response.text, "ALFA") == set(), url
        seen += response.text
    # The crawl was signed in and did see the client's own records
    for record in "project sent receipt quote issue approval comment notification message activity".split():
        assert marker("ALFA", record) in seen, record

    for url, status in _record_urls(RECORD_PAGES, world["BETA"]):
        response = browser.get(url)
        assert response.status_code == status, url
        assert foreign_markers(response.text, "ALFA") == set(), url


@BOTH_LOGINS
def test_portal_changes_one_client(world, portal_as, mode):
    before = _stored(world["BETA"])
    browser = portal_as("ALFA", mode)
    form = {"comment": "text", "reason": "text", "signature_data": "data:image/png;base64,AAAA"}
    for url, status in _record_urls(RECORD_ACTIONS, world["BETA"]):
        assert browser.post(url, data=form).status_code == status, url
    assert _stored(world["BETA"]) == before


def test_api_token_serves_one_client(world, api_as):
    api, beta = api_as("ALFA"), world["BETA"]
    before = _stored(beta)
    seen = ""
    for endpoint in sorted(API_LISTS):
        # The client comes from the token, whatever the request names
        response = api.get(url_for(endpoint, _external=False, client_id=beta.client_id))
        assert response.status_code == 200, endpoint
        assert foreign_markers(response.text, "ALFA") == set(), endpoint
        seen += response.text
    for record in ("project", "sent", "entry", "message"):
        assert marker("ALFA", record) in seen, record

    for url, status in _record_urls(API_RECORDS, beta):
        response = api.get(url)
        assert response.status_code in (status, 404), url  # 404: a draft or a cancelled invoice
        assert foreign_markers(response.text, "ALFA") == set(), url
    for url, status in _record_urls(API_RECORD_ACTIONS, beta):
        assert api.post(url, json={"reason": "text"}).status_code == status, url
    for endpoint in API_CLIENT_ACTIONS:
        response = api.post(url_for(endpoint, _external=False), json={"body": "Hello", "client_id": beta.client_id})
        assert response.status_code == 201, endpoint
    assert _stored(beta) == before


@BOTH_LOGINS
def test_portal_files_are_of_one_client(app, world, portal_as, admin_user, tmp_path, monkeypatch, mode):
    folder = tmp_path / "static" / "uploads"
    folder.mkdir(parents=True)
    files = {}
    for code, records in world.items():
        owners = (("client", ClientAttachment, records.client_id), ("project", ProjectAttachment, records.project_id))
        for kind, model, owner_id in owners:
            name = marker(code, f"{kind}-file")
            (folder / name).write_text(name)
            files[name] = model(owner_id, name, name, f"uploads/{name}", len(name), admin_user.id)
            files[name].is_visible_to_client = True
    db.session.add_all(files.values())
    db.session.commit()
    assert app.jinja_loader  # templates stay where they are, only the uploads move
    monkeypatch.setattr(app, "root_path", str(tmp_path))

    browser = portal_as("ALFA", mode)
    for kind in ("client", "project"):
        own, foreign = marker("ALFA", f"{kind}-file"), marker("BETA", f"{kind}-file")
        url = "/client-portal/documents/{}/download?type=" + kind
        assert browser.get(url.format(files[own].id)).text == own
        response = browser.get(url.format(files[foreign].id))
        assert response.status_code == 302 and foreign not in response.text

    listed = []
    monkeypatch.setattr(
        "app.routes.client_portal.render_template",
        lambda template, **values: listed.extend(file.filename for file in values["attachments"]) or "",
    )
    browser.get("/client-portal/documents")
    assert sorted(listed) == [marker("ALFA", "client-file"), marker("ALFA", "project-file")]
