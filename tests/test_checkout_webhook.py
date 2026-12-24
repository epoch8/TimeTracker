"""Tests for CheckoutService webhook handling (money path).

Focuses on the two cases that matter most for a payment webhook:
  * an invalid provider signature is rejected (no payment recorded), and
  * a valid webhook is idempotent under re-delivery (no duplicate Payment).

The payment provider is faked via app.payments.registry.get_provider so the
verify_webhook result is fully controlled.
"""

import hashlib
import hmac
import json
import time
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

import pytest
from factories import InvoiceFactory
from sqlalchemy.exc import OperationalError

pytestmark = [pytest.mark.integration]

from app import db
from app.models import Payment
from app.models.payment_gateway import PaymentGateway, PaymentTransaction
from app.payments.base import WebhookResult
from app.services.checkout_service import CheckoutService


class _FakeProvider:
    def __init__(self, webhook: WebhookResult):
        self._webhook = webhook

    def verify_webhook(self, payload, headers):
        return self._webhook


@pytest.fixture
def gateway(app):
    gw = PaymentGateway(
        name="test-stripe",
        provider="stripe",
        config='{"api_key": "sk_test", "webhook_secret": "whsec_test"}',
        is_active=True,
        is_test_mode=True,
    )
    db.session.add(gw)
    db.session.commit()
    return gw


def _valid_webhook(invoice_id):
    return WebhookResult(
        valid=True,
        event_type="payment_intent.succeeded",
        transaction_id="tx_idem_1",
        invoice_id=invoice_id,
        amount=Decimal("100.00"),
        currency="EUR",
        raw={"id": "evt_1"},
    )


def test_invalid_signature_is_rejected(app, gateway, invoice):
    bad = WebhookResult(valid=False, message="Invalid signature")
    with patch("app.payments.registry.get_provider", return_value=_FakeProvider(bad)):
        result = CheckoutService().complete_webhook(gateway, b"{}", {})
    assert result["success"] is False
    assert result["status"] == 400
    assert Payment.query.filter_by(invoice_id=invoice.id).count() == 0


def test_unrelated_event_is_ignored(app, gateway, invoice):
    wh = WebhookResult(valid=True, event_type="customer.created", transaction_id="tx_x", invoice_id=invoice.id)
    with patch("app.payments.registry.get_provider", return_value=_FakeProvider(wh)):
        result = CheckoutService().complete_webhook(gateway, b"{}", {})
    assert result["success"] is True
    assert result["status"] == 200
    assert Payment.query.filter_by(invoice_id=invoice.id).count() == 0


def test_valid_webhook_records_single_payment(app, gateway, invoice):
    wh = _valid_webhook(invoice.id)
    with patch("app.payments.registry.get_provider", return_value=_FakeProvider(wh)):
        result = CheckoutService().complete_webhook(gateway, b"{}", {})
    assert result["status"] == 200
    assert Payment.query.filter_by(gateway_transaction_id="tx_idem_1").count() == 1
    assert PaymentTransaction.query.filter_by(transaction_id="tx_idem_1").count() == 1


def test_replayed_webhook_is_idempotent(app, gateway, invoice):
    wh = _valid_webhook(invoice.id)
    with patch("app.payments.registry.get_provider", return_value=_FakeProvider(wh)):
        service = CheckoutService()
        service.complete_webhook(gateway, b"{}", {})
        # Same transaction redelivered
        service.complete_webhook(gateway, b"{}", {})

    assert Payment.query.filter_by(gateway_transaction_id="tx_idem_1").count() == 1
    assert PaymentTransaction.query.filter_by(transaction_id="tx_idem_1").count() == 1


@pytest.fixture
def sent_invoice(gateway, invoice):
    invoice.subtotal = invoice.total_amount = Decimal("100.00")
    invoice.tax_rate = invoice.tax_amount = Decimal("0")
    invoice.status = "sent"
    db.session.commit()
    return invoice


def _report(client, invoice, **changes):
    """The answer to the provider that reports a payment"""
    webhook = replace(_valid_webhook(invoice.id), **changes)
    with patch("app.payments.registry.get_provider", return_value=_FakeProvider(webhook)):
        return client.post("/payment-gateways/stripe/webhook", data=b"{}").status_code


def _recorded(invoice):
    db.session.expire_all()
    return [(row.amount, row.currency, row.status) for row in Payment.query], invoice.amount_paid or 0, invoice.status


@pytest.mark.parametrize("failure", ["invoice is held", "transaction not saved", "payment not saved", "number is used"])
def test_failed_payment_is_recorded_by_the_repeat(client, sent_invoice, failure, monkeypatch):
    """The provider repeats a report that is answered with 500, so the money is not lost"""
    from app.utils.billing_entities import DuplicatePrintedNumber

    locked = OperationalError("UPDATE invoices", {}, Exception("database is locked"))
    real_commit, commits = db.session.commit, []

    def commit():
        commits.append(1)
        if len(commits) == {"transaction not saved": 1, "payment not saved": 3}[failure]:
            raise locked
        real_commit()

    def no_number(*args, **kwargs):
        db.session.rollback()
        return {"success": False, "number_error": DuplicatePrintedNumber("20", "INV-20", sent_invoice)}

    with monkeypatch.context() as patched:
        if failure == "invoice is held":
            patched.setattr("app.repositories.InvoiceRepository.lock", lambda *args: (_ for _ in ()).throw(locked))
        elif failure == "number is used":
            patched.setattr("app.services.InvoiceService.transition_status", no_number)
        else:
            patched.setattr(db.session, "commit", commit)
        assert _report(client, sent_invoice) == 500
    assert _recorded(sent_invoice) == ([], 0, "sent")

    for _repeat in range(2):
        assert _report(client, sent_invoice) == 200
        assert _recorded(sent_invoice) == ([(Decimal("100.00"), "EUR", "completed")], Decimal("100.00"), "paid")
    assert PaymentTransaction.query.one().status == "completed"


@pytest.mark.parametrize(
    "changes, invoice_status, kept",
    [
        ({"currency": "GEL"}, "sent", [(Decimal("100.00"), "GEL", "pending")]),
        ({"amount": Decimal("0")}, "sent", []),
        ({"invoice_id": 999999}, "sent", []),
        ({}, "cancelled", []),
    ],
    ids=["other currency", "no amount", "no such invoice", "cancelled"],
)
def test_report_that_a_repeat_cannot_change_is_accepted(client, sent_invoice, changes, invoice_status, kept):
    """Money in another currency is already taken: it is kept as pending, once, and not counted"""
    sent_invoice.status = invoice_status
    db.session.commit()
    for _repeat in range(2):
        assert _report(client, sent_invoice, **changes) == 200
        assert _recorded(sent_invoice) == (kept, 0, invoice_status)


@pytest.mark.parametrize("same_invoice", [True, False])
def test_one_provider_transaction_is_recorded_on_one_invoice(sent_invoice, same_invoice):
    """The client comes back from PayPal and PayPal reports the same capture by webhook"""
    from app.payments.paypal_provider import PayPalProvider

    gateway = PaymentGateway(name="test-paypal", provider="paypal", config="{}", is_active=True, is_test_mode=True)
    db.session.add(gateway)
    db.session.commit()
    reported = sent_invoice if same_invoice else InvoiceFactory(client_id=sent_invoice.client_id, status="sent")
    reported_id = reported.id
    row = {"id": "CAPTURE-1", "amount": {"value": "100.00", "currency_code": "EUR"}}
    order = {"purchase_units": [{"payments": {"captures": [row]}}]}
    provider = PayPalProvider({}, is_test_mode=True)
    provider.capture_order = lambda order_id: {"success": True, "data": order}
    provider.verify_webhook = lambda payload, headers: replace(
        _valid_webhook(reported_id), event_type="PAYMENT.CAPTURE.COMPLETED", transaction_id="CAPTURE-1"
    )
    with patch("app.payments.registry.get_provider", return_value=provider):
        assert CheckoutService().capture_paypal_return(gateway, "ORDER-1", sent_invoice.id)["success"]
        assert CheckoutService().complete_webhook(gateway, b"{}", {})["success"]

    assert _recorded(sent_invoice) == ([(Decimal("100.00"), "EUR", "completed")], Decimal("100.00"), "paid")


class TestWithCsrfProtection:
    """The provider has no CSRF token: the signature says who sent the message"""

    @pytest.fixture
    def app_config(self, app_config):
        """CSRF protection is turned on when the application is created"""
        return {**app_config, "WTF_CSRF_ENABLED": True}

    @pytest.mark.security
    @pytest.mark.parametrize(
        "secret, changed, status, recorded",
        [
            (b"whsec_test", False, 200, ([(Decimal("100.00"), "EUR", "completed")], Decimal("100.00"), "paid")),
            (b"whsec_test", True, 400, ([], 0, "sent")),
            (b"whsec_other", False, 400, ([], 0, "sent")),
            (None, False, 400, ([], 0, "sent")),
        ],
        ids=["signed", "changed on the way", "other secret", "not signed"],
    )
    def test_stripe_message_is_accepted_by_its_signature(self, client, sent_invoice, secret, changed, status, recorded):
        intent = {"id": "pi_1", "object": "payment_intent", "amount_received": 10000, "currency": "eur"}
        intent["metadata"] = {"invoice_id": str(sent_invoice.id)}
        event = {"id": "evt_1", "object": "event", "type": "payment_intent.succeeded", "data": {"object": intent}}
        body, sent_at, headers = json.dumps(event), int(time.time()), {}
        if secret:
            signature = hmac.new(secret, f"{sent_at}.{body}".encode(), hashlib.sha256).hexdigest()
            headers["Stripe-Signature"] = f"t={sent_at},v1={signature}"
        if changed:
            body = body.replace("10000", "20000")

        answer = client.post(
            "/payment-gateways/stripe/webhook", data=body, content_type="application/json", headers=headers
        )

        refused = {"error": "Invalid Stripe webhook signature"}
        assert (answer.status_code, answer.get_json()) == (status, {"status": "success"} if recorded[0] else refused)
        assert _recorded(sent_invoice) == recorded
