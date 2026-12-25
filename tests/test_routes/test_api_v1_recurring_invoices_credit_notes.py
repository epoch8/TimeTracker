"""
Tests for recurring invoices and credit notes API routes with eager loading.
"""

import pytest

pytestmark = [pytest.mark.api, pytest.mark.integration]

from datetime import date, timedelta
from decimal import Decimal

from app.models import ApiToken, CreditNote, Invoice, RecurringInvoice


class TestAPIRecurringInvoicesCreditNotes:
    """Tests for recurring invoices and credit notes routes"""

    @pytest.fixture
    def api_token(self, app, user):
        """Create an API token for testing"""
        token, plain_token = ApiToken.create_token(
            user_id=user.id,
            name="Test API Token",
            scopes="read:recurring_invoices,write:recurring_invoices,read:invoices,write:invoices",
        )
        from app import db

        db.session.add(token)
        db.session.commit()
        return token, plain_token

    @pytest.fixture
    def client_with_token(self, app, api_token):
        """Create a test client with API token"""
        token, plain_token = api_token
        test_client = app.test_client()
        test_client.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {plain_token}"
        return test_client

    def test_list_recurring_invoices_uses_eager_loading(self, app, client_with_token, recurring_invoice):
        """Test that list_recurring_invoices uses eager loading"""
        response = client_with_token.get("/api/v1/recurring-invoices")

        assert response.status_code == 200
        data = response.get_json()
        assert "recurring_invoices" in data
        assert "pagination" in data

    def test_get_recurring_invoice_uses_eager_loading(self, app, client_with_token, recurring_invoice):
        """Test that get_recurring_invoice uses eager loading"""
        response = client_with_token.get(f"/api/v1/recurring-invoices/{recurring_invoice.id}")

        assert response.status_code == 200
        data = response.get_json()
        assert "recurring_invoice" in data
        assert data["recurring_invoice"]["id"] == recurring_invoice.id

    def test_list_credit_notes_uses_eager_loading(self, app, client_with_token, invoice):
        """Test that list_credit_notes uses eager loading"""
        from app import db

        credit_note = CreditNote(
            invoice_id=invoice.id, credit_number="CN-TEST-001", amount=100.00, reason="Test credit", created_by=1
        )
        db.session.add(credit_note)
        db.session.commit()

        response = client_with_token.get("/api/v1/credit-notes")

        assert response.status_code == 200
        data = response.get_json()
        assert "credit_notes" in data
        assert "pagination" in data

    def test_get_credit_note_uses_eager_loading(self, app, client_with_token, invoice):
        """Test that get_credit_note uses eager loading"""
        from app import db

        credit_note = CreditNote(
            invoice_id=invoice.id, credit_number="CN-TEST-002", amount=50.00, reason="Test credit", created_by=1
        )
        db.session.add(credit_note)
        db.session.commit()

        response = client_with_token.get(f"/api/v1/credit-notes/{credit_note.id}")

        assert response.status_code == 200
        data = response.get_json()
        assert "credit_note" in data
        assert data["credit_note"]["id"] == credit_note.id

    @staticmethod
    def _sent_invoice_of_1000(invoice):
        from app import db

        invoice.status = "sent"
        invoice.subtotal = invoice.total_amount = Decimal("1000")
        db.session.commit()

    @pytest.mark.parametrize("extra, status, left", [({"issue": True}, "issued", 800), ({}, "draft", 1000)])
    def test_api_issue(self, app, client_with_token, invoice, extra, status, left):
        """A credit note made through the API reduces what is owed once it is issued"""
        from app import db

        self._sent_invoice_of_1000(invoice)

        response = client_with_token.post(
            "/api/v1/credit-notes", json={"invoice_id": invoice.id, "amount": 200, **extra}
        )

        assert response.status_code == 201
        assert response.get_json()["credit_note"]["status"] == status
        db.session.refresh(invoice)
        assert invoice.outstanding_amount == left

    @pytest.mark.parametrize("amount, left", [("150.25", "49.75"), (None, "200.00")], ids=["changed", "deleted"])
    def test_api_change_of_an_issued_note_reopens_the_invoice(
        self, app, client_with_token, user, invoice, amount, left
    ):
        """The line and the total of the note follow its amount: the document credits what the invoice counts"""
        from app import db
        from app.services import PaymentService
        from app.services.credit_note_service import CreditNoteService

        self._sent_invoice_of_1000(invoice)
        note = CreditNoteService.create_amount_credit(invoice, user.id, Decimal("200"), auto_issue=True)
        assert PaymentService().create_payment(invoice.id, Decimal("800"), date.today(), user.id)["success"]
        assert invoice.status == "paid"

        url = f"/api/v1/credit-notes/{note.id}"
        response = client_with_token.patch(url, json={"amount": amount}) if amount else client_with_token.delete(url)

        assert response.status_code == 200
        db.session.refresh(invoice)
        assert (invoice.status, invoice.payment_status) == ("sent", "partially_paid")
        assert (invoice.amount_paid, invoice.outstanding_amount) == (Decimal("800"), Decimal(left))
        if amount:
            db.session.refresh(note)
            line = note.items.one()
            assert {note.amount, note.total_amount, line.unit_price, line.total_amount} == {Decimal(amount)}

    def test_api_amount_of_a_note_with_invoice_lines_is_refused(self, app, client_with_token, user, invoice):
        """Its lines say what is credited. The same amount sent back with a new reason is no change"""
        from app import db
        from app.models import InvoiceItem
        from app.services.credit_note_service import CreditNoteService

        db.session.add(InvoiceItem(invoice.id, "Work", Decimal("2"), Decimal("500")))
        db.session.flush()
        invoice.calculate_totals()
        invoice.status = "sent"
        db.session.commit()
        note = CreditNoteService.create_full_credit(invoice, user.id)
        url, total = f"/api/v1/credit-notes/{note.id}", note.total_amount

        response = client_with_token.patch(url, json={"amount": 50, "reason": "Less"})
        assert (response.status_code, response.get_json()["error_code"]) == (400, "credit_note_refused")
        assert client_with_token.put(url, json={"amount": float(total), "reason": "Typo"}).status_code == 200

        db.session.refresh(note)
        assert (note.amount, note.total_amount, note.reason) == (total, total, "Typo")

    @pytest.mark.parametrize(
        "body, invoice_status, error_code",
        [
            ({"amount": 200, "issue": "yes"}, "sent", "validation_error"),
            ({"amount": -200, "issue": True}, "sent", "validation_error"),
            ({"amount": "NaN"}, "sent", "validation_error"),
            ({"amount": 200, "issue": True}, "draft", "credit_note_refused"),
        ],
    )
    def test_api_refuses_a_credit_note_that_cannot_count(
        self, app, client_with_token, invoice, body, invoice_status, error_code
    ):
        from app import db

        invoice.status = invoice_status
        db.session.commit()
        response = client_with_token.post("/api/v1/credit-notes", json={"invoice_id": invoice.id, **body})
        assert (response.status_code, response.get_json()["error_code"]) == (400, error_code)
        assert CreditNote.query.count() == 0
