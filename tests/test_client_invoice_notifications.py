"""The client hears of an invoice once, when it is issued, and of a quote once, when it is made visible."""

from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest

from app import db
from app.models import Contact, QuoteItem
from app.models.client_notification import ClientNotification, ClientNotificationPreferences
from app.models.client_survey import ClientSurvey
from app.services import InvoiceService
from app.services.client_notification_service import ClientNotificationService
from app.services.payment_service import PaymentService
from app.utils.billing_entities import send_issue_notifications

pytestmark = [pytest.mark.integration, pytest.mark.invoices]


@pytest.fixture
def emails(app, test_client, user):
    """Texts of the notifications sent by email to the client's contact."""
    db.session.add(ClientNotificationPreferences(client_id=test_client.id))
    db.session.add(Contact(test_client.id, "Pat", "Contact", user.id, email="pat@example.com"))
    db.session.commit()
    sent = []
    with patch("app.services.client_notification_service.send_template_email") as send:
        send.side_effect = lambda **email: sent.append(email["notification"].message)
        yield sent


@pytest.fixture
def draft(invoice_with_items):
    """A draft of 1260.00 that no legal entity numbers."""
    return invoice_with_items[0]


@pytest.fixture
def announced_draft(draft):
    """The draft, with the notification earlier versions sent when it was created; the client has read it."""
    notice = ClientNotification(client_id=draft.client_id, type="invoice_created", title="New Invoice: OLD-1")
    notice.message = "A new invoice has been created for 800.00 EUR."
    notice.link_url, notice.extra_data = f"/client-portal/invoices/{draft.id}", {"invoice_id": draft.id}
    notice.is_read, notice.read_at, notice.created_at = True, datetime(2026, 11, 2), datetime(2026, 11, 1)
    db.session.add(notice)
    db.session.commit()
    return draft


def _rows():
    """The notifications as the database holds them."""
    return db.session.execute(db.select(ClientNotification.__table__).order_by(ClientNotification.id)).all()


def _issue(invoice):
    assert InvoiceService().transition_status(invoice, "issued")["success"]
    db.session.commit()
    send_issue_notifications()  # what the end of a request does


def test_invoice_is_announced_once_when_it_is_issued(draft, admin_authenticated_client, emails):
    ClientNotificationService().notify_invoice_created(draft.id, draft.client_id)  # what the create routes call
    assert _rows() == []
    for status in ("issued", "sent"):
        response = admin_authenticated_client.post(f"/invoices/{draft.id}/status", data={"new_status": status})
        assert response.status_code == 200
        assert [row.title for row in _rows()] == [f"New Invoice: {draft.invoice_number}"]
    ClientNotificationService().notify_invoice_created(draft.id, draft.client_id)
    assert len(_rows()) == len(emails) == 1


def test_issue_renews_the_notification_about_the_draft(announced_draft, emails):
    (before,) = _rows()
    _issue(announced_draft)
    db.session.rollback()  # only what was committed counts
    (after,) = _rows()
    assert after.id == before.id
    assert after.title == f"New Invoice: {announced_draft.invoice_number}"
    assert after.message == "A new invoice has been created for 1260.00 EUR."
    assert (after.is_read, after.read_at) == (False, None)
    assert after.created_at > before.created_at
    assert emails == [after.message]


@pytest.mark.parametrize(
    "amount, told", [("100", []), ("1260", ["invoice_created", "invoice_paid"])], ids=["part", "whole"]
)
def test_payment_of_a_draft_is_told_when_it_makes_an_invoice(draft, user, monkeypatch, amount, told):
    """A part payment leaves the draft a draft; a payment that covers it makes a paid invoice."""
    receipts = []
    monkeypatch.setattr(PaymentService, "_send_receipt_email", lambda *args: receipts.append(args))
    draft.client_email = "client@example.com"
    db.session.commit()
    assert PaymentService().create_payment(draft.id, Decimal(amount), date(2026, 12, 1), user.id)["success"]
    send_issue_notifications()
    assert sorted(row.type for row in _rows()) == told
    assert ClientSurvey.query.count() == len(receipts) == len(told) // 2


def test_quote_is_announced_once_with_the_saved_total(quote, admin_authenticated_client, emails):
    """Lines of 100 and 50; the 50 is removed and 900 added in the save that shows the quote to the client."""
    design, hosting = QuoteItem(quote.id, "Design", 1, 100), QuoteItem(quote.id, "Hosting", 1, 50)
    db.session.add_all([design, hosting])
    db.session.commit()
    before, after = [(design.id, 100), (hosting.id, 50)], [(design.id, 100), ("", 900)]

    def save(lines, **visible):
        form = {"title": quote.title, "currency_code": "EUR", **visible}
        form.update({"item_id[]": [line[0] for line in lines], "item_price[]": [line[1] for line in lines]})
        form.update({"item_description[]": ["Work"] * len(lines), "item_quantity[]": ["1"] * len(lines)})
        assert admin_authenticated_client.post(f"/quotes/{quote.id}/edit", data=form).status_code == 302
        return [row.message for row in _rows()]

    assert save(before) == []
    assert save(after, visible_to_client="on") == ["A new quote has been created for 1000.00 EUR."]
    save(before)
    assert len(save(before, visible_to_client="on")) == len(emails) == 1
