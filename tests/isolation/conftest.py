"""Two clients with the same kinds of records, and browsers signed in through the real login forms."""

from dataclasses import dataclass
from datetime import date
from typing import Callable, Dict, List

import pytest
from factories import ClientFactory, InvoiceFactory, PrepaymentFactory, ProjectFactory, TimeEntryFactory, UserFactory
from flask import g
from flask.testing import FlaskClient

from app import db
from app.models import (
    Activity,
    ApiToken,
    Client,
    ClientNotification,
    Comment,
    Contact,
    Issue,
    PrepaymentReceipt,
    Quote,
    User,
)
from app.models.client_message import ClientMessage
from app.models.client_time_approval import ClientTimeApproval

from .markers import marker

PASSWORD = "password123"
INVOICE_STATUSES = ("draft", "issued", "sent", "overdue", "paid", "cancelled")


class Browser(FlaskClient):
    """A test client that shares nothing with another one.

    The ``app`` fixture keeps one application context open for the whole test, so ``flask.g`` would carry
    the signed-in user from one request to the next. A real request starts with an empty ``g``.
    """

    def open(self, *args, **kwargs):
        for name in list(g):
            g.pop(name)
        return super().open(*args, **kwargs)


@dataclass
class ClientRecords:
    """Ids of what one client has."""

    client_id: int
    invoice_ids: Dict[str, int]  # by status
    project_id: int
    quote_id: int
    issue_id: int
    approval_id: int
    notification_id: int
    prepayment_id: int

    def ids(self, record: str) -> List[int]:
        """Ids of a kind of record, as a list."""
        value = getattr(self, record)
        return list(value.values()) if isinstance(value, dict) else [value]


def _create_client(code: str, staff: User) -> ClientRecords:
    """One client with a record of each kind the portal shows; every text carries the client's marker."""
    name = code.lower()
    client = ClientFactory(name=marker(code, "client"))
    client.portal_enabled, client.portal_username = True, f"{name}-portal"
    client.set_portal_password(PASSWORD)
    portal_user = UserFactory(username=f"{name}-user")
    portal_user.client_id = client.id
    portal_user.client_portal_enabled = portal_user.portal_only = True
    portal_user.set_password(PASSWORD)

    project = ProjectFactory(name=marker(code, "project"), client_id=client.id)
    entry = TimeEntryFactory(user_fk=staff, project_fk=project, notes=marker(code, "entry"))
    invoices = {}
    for status in INVOICE_STATUSES:
        # Built, not created: a status that changes after the first flush would issue the invoice
        invoice = InvoiceFactory.build(invoice_number=marker(code, status), project_fk=project, created_by=staff.id)
        invoice.status = status
        db.session.add(invoice)
        invoices[status] = invoice
    quote = Quote(marker(code, "quote"), client.id, "Quote", staff.id, status="sent", visible_to_client=True)
    issue = Issue(client.id, marker(code, "issue"), project_id=project.id)
    approval = ClientTimeApproval(
        time_entry_id=entry.id,
        project_id=project.id,
        client_id=client.id,
        requested_by=staff.id,
        request_comment=marker(code, "approval"),
    )
    notification = ClientNotification(
        client_id=client.id, type="project_milestone", title=marker(code, "notification"), message="Done"
    )
    receipt = PrepaymentReceipt(received_on=date(2026, 1, 12), amount=12000, created_by=staff.id)
    receipt.reference, receipt.note = marker(code, "receipt"), marker(code, "note")
    prepayment = PrepaymentFactory(client=client, receipts=[receipt])
    activity = Activity(user_id=staff.id, action="updated", entity_type="project", entity_id=project.id)
    activity.description = marker(code, "activity")
    db.session.add_all(
        [quote, issue, approval, notification, activity]
        + [
            Contact(client.id, "Pat", "Contact", staff.id, email=f"{name}-contact@example.com"),
            Comment(marker(code, "comment"), user_id=staff.id, project_id=project.id, is_internal=False),
            ClientMessage(client_id=client.id, sender_type="staff", sender_id=staff.id, body=marker(code, "message")),
        ]
    )
    db.session.commit()
    return ClientRecords(
        client_id=client.id,
        invoice_ids={status: invoice.id for status, invoice in invoices.items()},
        project_id=project.id,
        quote_id=quote.id,
        issue_id=issue.id,
        approval_id=approval.id,
        notification_id=notification.id,
        prepayment_id=prepayment.id,
    )


@pytest.fixture
def world(app, admin_user) -> Dict[str, ClientRecords]:
    """Two clients of one installation, "ALFA" and "BETA"."""
    app.test_client_class = Browser
    return {code: _create_client(code, admin_user) for code in ("ALFA", "BETA")}


@pytest.fixture
def alfa(world) -> Client:
    """The first of the two clients."""
    return db.session.get(Client, world["ALFA"].client_id)


@pytest.fixture
def staff(app, admin_user) -> Browser:
    """A browser with a signed-in administrator."""
    app.test_client_class = Browser
    browser = app.test_client()
    response = browser.post("/login", data={"username": admin_user.username, "password": PASSWORD})
    assert response.status_code == 302
    return browser


@pytest.fixture
def portal_as(app, world) -> Callable[[str, str], Browser]:
    """``portal_as("ALFA", "native")``: a browser signed in with the client's own login, or as its portal user."""

    def sign_in(code: str, mode: str) -> Browser:
        browser = app.test_client()
        page, name = {"native": ("/client-portal/login", "portal"), "user": ("/login", "user")}[mode]
        response = browser.post(page, data={"username": f"{code.lower()}-{name}", "password": PASSWORD})
        assert response.status_code == 302 and "/client-portal" in response.location
        return browser

    return sign_in


@pytest.fixture
def api_as(app, world, admin_user) -> Callable[[str], Browser]:
    """``api_as("ALFA")``: a caller of the portal API whose token is bound to that client."""

    def connect(code: str) -> Browser:
        token, plain = ApiToken.create_token(
            admin_user.id, f"Portal {code}", scopes="portal:read,portal:write", client_id=world[code].client_id
        )
        db.session.add(token)
        db.session.commit()
        caller = app.test_client()
        caller.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {plain}"
        return caller

    return connect


@pytest.fixture
def plain_pdf(monkeypatch):
    """Print the invoice number instead of a PDF: text inside a real PDF is compressed and can't be searched."""
    monkeypatch.setattr(
        "app.utils.pdf_generator.InvoicePDFGenerator.generate_pdf", lambda self: self.invoice.invoice_number.encode()
    )
    monkeypatch.setattr("app.utils.invoice_receipts.attach_invoice_files", lambda pdf, *args: (pdf, []))
