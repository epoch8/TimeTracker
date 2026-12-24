"""
Service for payment business logic.
"""

import logging
from datetime import date
from decimal import Decimal
from itertools import groupby
from operator import attrgetter
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from flask_babel import gettext as _

from app import db
from app.constants import WebhookEvent
from app.models import Invoice, Payment, PaymentTransaction
from app.repositories import InvoiceRepository, PaymentRepository
from app.utils.db import safe_commit
from app.utils.event_bus import emit_event

# No money came in (or it went back): the currency of such a payment does not matter
NOT_RECEIVED_STATUSES = ("failed", "refunded")
# Payment.amount is Numeric(10, 2)
MAX_AMOUNT = Decimal("100000000")


class PaymentChange(NamedTuple):
    """What a changed payment did to its invoice.

    ``error``: the failure to return when the draft could not get its number, so nothing must be saved.
    ``warnings``: the stock could not be updated.
    """

    error: Optional[Dict[str, Any]] = None
    warnings: Tuple[str, ...] = ()


def lock_invoice(invoice: Invoice) -> None:
    """Hold the invoice until the transaction ends. Call it before reading what is paid."""
    InvoiceRepository().lock(invoice)


def lock_payment(payment: Payment) -> None:
    """``lock_invoice`` for the invoice of a payment, and read the payment again too."""
    lock_invoice(payment.invoice)
    db.session.refresh(payment)


def mark_paid_when_settled(
    invoice: Invoice, actor_id: Optional[int] = None, rollback_on_number_error: bool = True
) -> PaymentChange:
    """Money came in and nothing is left to pay: the invoice becomes paid through ``transition_status``.

    That bills its time entries (a draft paid in full included). ``force`` because the status map has no
    draft or issued -> paid step for a manual change; a cancelled invoice keeps its status.
    """
    if invoice.status in ("paid", "cancelled") or not invoice.is_settled or not invoice.amount_paid:
        return PaymentChange()
    from app.services import InvoiceService
    from app.utils import billing_entities as billing

    result = InvoiceService().transition_status(
        invoice, "paid", actor_id=actor_id, force=True, rollback_on_number_error=rollback_on_number_error
    )
    number_error = result.get("number_error")
    if number_error is not None:
        message = billing.issue_error_text(number_error)
        return PaymentChange(error={"success": False, "message": message, "error": number_error.code})
    warnings = tuple(result.get("warnings") or ())
    for warning in warnings:
        logging.getLogger(__name__).warning(
            "Invoice %s is paid, but its stock was not updated: %s", invoice.id, warning
        )
    return PaymentChange(warnings=warnings)


def payment_currency(currency: Any, invoice: Invoice) -> str:
    """The code to compare and store: upper case, and the invoice's own when none is given."""
    return str(currency or "").strip().upper() or (invoice.currency_code or "EUR").strip().upper()


def payment_currency_error(invoice: Invoice, currency: Optional[str]) -> Optional[str]:
    """Why a payment in ``currency`` cannot count on the invoice, or None. Amounts are never converted."""
    expected, given = payment_currency(None, invoice), payment_currency(currency, invoice)
    if given == expected:
        return None
    return _(
        "The invoice is in %(invoice)s and the payment is in %(payment)s. Correct the invoice into %(payment)s and "
        "check its prices; or record the amount in %(invoice)s and mention %(payment)s in "
        "the notes.",
        invoice=expected,
        payment=given,
    )


def payment_update_error(payment: Payment, amount: Decimal, currency: Optional[str], status: str) -> Optional[str]:
    """Why a payment cannot be saved with these values, or None.

    A payment that is already in another currency keeps its notes editable and can be refunded, failed or
    set back to pending. Its amount or currency cannot change, and it cannot count again, while the
    currencies differ.
    """
    if status in NOT_RECEIVED_STATUSES:
        return None
    same_money = amount == payment.amount and payment_currency(currency, payment.invoice) == payment_currency(
        payment.currency, payment.invoice
    )
    if same_money and (status != "completed" or payment.status == "completed"):
        return None
    return payment_currency_error(payment.invoice, currency)


def prepayment_draw_error(payment: Payment) -> Optional[str]:
    """Why the payment cannot be changed or deleted by hand, or None.

    Such a payment takes money from the client's prepayment, so a change of it would change what is left there.
    And there is nothing to refund: the client paid the prepayment, not this invoice.
    """
    if not payment.is_prepayment_draw:
        return None
    return _("This payment was made from the client's prepayment. It cannot be changed, refunded or deleted here.")


def payment_amount_error(amount: Decimal, limit: Decimal = MAX_AMOUNT) -> Optional[str]:
    """Why ``amount`` cannot be recorded, or None. Rounded it is at least one cent and below the ``limit``."""
    if not amount.is_finite():
        return _("Invalid payment amount")
    rounded = round(max(Decimal("0"), min(amount, limit)), 2)
    if not rounded:
        return _("Payment amount must be greater than zero")
    return _("The amount is too large") if rounded >= limit else None


class PaymentService:
    """Service for payment operations"""

    def __init__(self):
        self.payment_repo = PaymentRepository()
        self.invoice_repo = InvoiceRepository()

    def payment_rows(self, invoice: Invoice) -> Decimal:
        """Sum of the completed payments now. Take it after ``lock_invoice``, before changing a payment."""
        return self.payment_repo.get_total_for_invoice(invoice.id)

    def apply_payment_change(
        self,
        invoice: Invoice,
        rows_before: Decimal,
        actor_id: Optional[int] = None,
        rollback_on_number_error: bool = True,
    ) -> PaymentChange:
        """Bring the invoice in line with its payments after one was added, changed or removed. Does not commit.

        Recording, changing and deleting a payment all end here, so that every way counts alike.
        An invoice marked as paid by hand has an amount paid that no payment explains. It covers only what the
        payments leave open, so a payment recorded later is not added to it. A refund takes off its own sum.
        """
        db.session.flush()
        rows = self.payment_rows(invoice)
        if rows == rows_before:
            return PaymentChange()  # a note, a date or a pending payment: no money moved

        zero = Decimal("0")
        paid_before = invoice.amount_paid or zero
        # Above the total nothing was marked by hand: an older version added the payment on top of the mark
        marked = max(zero, min(paid_before, invoice.total_amount or zero) - rows_before)
        invoice.amount_paid = rows + min(marked, max(zero, invoice.amount_to_settle - rows))
        invoice.update_payment_status()
        if invoice.status == "paid" and not invoice.is_settled:
            invoice.status = "sent"
        return mark_paid_when_settled(invoice, actor_id, rollback_on_number_error)

    def create_payment(
        self,
        invoice_id: int,
        amount: Decimal,
        payment_date: date,
        received_by: int,
        currency: Optional[str] = None,
        method: Optional[str] = None,
        reference: Optional[str] = None,
        notes: Optional[str] = None,
        status: str = "completed",
        gateway_transaction_id: Optional[str] = None,
        gateway_fee: Optional[Decimal] = None,
        already_received: bool = False,
    ) -> Dict[str, Any]:
        """
        Create a new payment.

        A payment in another currency than the invoice is refused. With ``already_received`` (a payment
        provider has taken the money) it is kept as pending instead, so it is seen but not counted.

        Returns:
            dict with 'success', 'message', and 'payment' keys
        """
        # Validate invoice
        invoice = self.invoice_repo.get_by_id(invoice_id)
        if not invoice:
            return {"success": False, "message": "Invoice not found", "error": "invalid_invoice"}

        self.invoice_repo.lock(invoice)
        # The provider may report one transaction twice at the same moment
        if gateway_transaction_id:
            recorded = self.payment_repo.get_by_gateway_transaction(invoice.id, gateway_transaction_id)
            if recorded:
                return {"success": True, "message": "Payment is already recorded", "payment": recorded}
        # A cancelled invoice has let go of its hours; a payment must not bring it back as paid
        if invoice.status == "cancelled":
            return {
                "success": False,
                "message": f"Invoice {invoice.invoice_number} is cancelled; payments cannot be recorded on it",
                "error": "invoice_cancelled",
            }

        # Validate amount
        amount_error = payment_amount_error(amount)
        if amount_error:
            return {"success": False, "message": amount_error, "error": "invalid_amount"}

        currency_error = payment_currency_error(invoice, currency)
        currency = payment_currency(currency, invoice)
        if currency_error and status not in NOT_RECEIVED_STATUSES:
            if not already_received:
                return {"success": False, "message": currency_error, "error": "currency_mismatch"}
            status = "pending"
            notes = _(
                "Received %(amount)s %(payment)s, the invoice is in %(invoice)s: not counted",
                amount=round(amount, 2),
                payment=currency,
                invoice=payment_currency(None, invoice),
            )

        rows = self.payment_rows(invoice)
        outstanding = invoice.outstanding_amount

        # Create payment
        payment = self.payment_repo.create(
            invoice_id=invoice_id,
            amount=amount,
            currency=currency,
            payment_date=payment_date,
            method=method,
            reference=reference,
            notes=notes,
            status=status,
            received_by=received_by,
            gateway_transaction_id=gateway_transaction_id,
            gateway_fee=gateway_fee,
        )

        # Calculate net amount
        payment.calculate_net_amount()

        change = self.apply_payment_change(invoice, rows_before=rows, actor_id=received_by)
        if change.error:
            return change.error

        overpayment_warning = None
        if status == "completed" and invoice.payment_status == "overpaid" and amount > outstanding >= 0:
            overpayment_warning = (
                f"Payment of {amount} exceeds outstanding amount of {outstanding}; invoice will be marked overpaid."
            )

        if not safe_commit("create_payment", {"invoice_id": invoice_id, "received_by": received_by}):
            return {
                "success": False,
                "message": "Could not create payment due to a database error",
                "error": "database_error",
            }

        # Emit domain event
        emit_event("payment.created", {"payment_id": payment.id, "invoice_id": invoice_id, "amount": float(amount)})

        if status == "completed" and invoice.is_settled:
            from app.utils.invoice_events import emit_invoice_event
            from app.utils.workflow_bridge import fire_invoice_paid_workflow

            emit_invoice_event(WebhookEvent.INVOICE_PAID.value, invoice, payment_id=payment.id)
            fire_invoice_paid_workflow(invoice, received_by)

        from app.services.client_visibility import is_invoice_visible

        # A part payment leaves a draft a draft: the client can't open it yet, so nothing goes out about it
        tell_client = status == "completed" and is_invoice_visible(invoice, invoice.client_id)

        # Notify client about payment received
        if tell_client:
            try:
                from app.services.client_notification_service import ClientNotificationService

                notification_service = ClientNotificationService()
                notification_service.notify_invoice_paid(invoice_id, invoice.client_id, float(amount))
            except Exception as e:
                import logging

                logger = logging.getLogger(__name__)
                logger.error(f"Failed to send client notification for payment {payment.id}: {e}", exc_info=True)

            try:
                from app.services.client_survey_service import ClientSurveyService

                ClientSurveyService().on_invoice_paid(invoice)
            except Exception as e:
                import logging

                logging.getLogger(__name__).error(
                    "Failed to send client survey for payment %s: %s", payment.id, e, exc_info=True
                )

        # Send payment receipt email to client if configured and email is available
        if tell_client and invoice.client_email:
            try:
                self._send_receipt_email(invoice, payment)
            except Exception as exc:
                import logging as _logging

                _logging.getLogger(__name__).error(
                    "Failed to send payment receipt email for payment %s: %s", payment.id, exc, exc_info=True
                )

        result = {"success": True, "message": "Payment created successfully", "payment": payment}
        if overpayment_warning:
            result["warning"] = overpayment_warning
            result["overpayment"] = True
        return result

    def _send_receipt_email(self, invoice, payment) -> None:
        """Send a payment receipt email to the invoice client. Errors are silently logged."""
        from app.models import Settings

        settings = Settings.get_settings()
        # Respect optional setting flag (default True when attribute missing)
        send_flag = getattr(settings, "send_payment_receipt_email", True)
        if not send_flag:
            return

        from app.utils.email import send_template_email

        send_template_email(
            to=invoice.client_email,
            subject=f"Payment Receipt — Invoice {invoice.display_number}",
            template="email/payment_receipt.html",
            client_name=invoice.client_name or "",
            invoice_number=invoice.display_number or str(invoice.id),
            amount=payment.amount,
            currency=payment.currency or invoice.currency_code or "EUR",
            payment_date=str(payment.payment_date),
            payment_method=payment.method or "",
            reference=payment.reference or "",
        )

    def get_invoice_payments(self, invoice_id: int) -> List[Payment]:
        """Get all payments for an invoice"""
        return self.payment_repo.get_by_invoice(invoice_id, include_relations=True)

    def get_total_paid(self, invoice_id: int) -> Decimal:
        """Get total amount paid for an invoice"""
        return self.payment_repo.get_total_for_invoice(invoice_id)

    def update_payment(self, payment_id: int, user_id: int, **kwargs) -> Dict[str, Any]:
        """
        Update a payment.

        Returns:
            dict with 'success', 'message', and 'payment' keys
        """
        payment = self.payment_repo.get_by_id(payment_id)
        if not payment:
            return {"success": False, "message": "Payment not found", "error": "not_found"}

        invoice = payment.invoice
        lock_payment(payment)
        draw_error = prepayment_draw_error(payment)
        if draw_error:
            return {"success": False, "message": draw_error, "error": "prepayment_draw"}
        amount_error = payment_amount_error(kwargs["amount"]) if "amount" in kwargs else None
        if amount_error:
            return {"success": False, "message": amount_error, "error": "invalid_amount"}
        if "currency" in kwargs:
            stated = str(kwargs["currency"] or "").strip()  # left empty: the payment keeps its own
            kwargs["currency"] = payment_currency(stated or payment.currency, invoice)
        currency_error = payment_update_error(
            payment,
            amount=kwargs.get("amount", payment.amount),
            currency=kwargs.get("currency", payment.currency),
            status=kwargs.get("status", payment.status),
        )
        if currency_error:
            return {"success": False, "message": currency_error, "error": "currency_mismatch"}

        rows = self.payment_rows(invoice)
        was_completed = payment.status == "completed"
        previous_status = payment.status

        # Update fields
        for field in ("currency", "method", "reference", "notes", "status"):
            if field in kwargs:
                setattr(payment, field, kwargs[field])
        if "amount" in kwargs:
            payment.amount = kwargs["amount"]
        if "payment_date" in kwargs:
            payment.payment_date = kwargs["payment_date"]

        # Recalculate net amount
        payment.calculate_net_amount()

        change = self.apply_payment_change(invoice, rows_before=rows, actor_id=user_id)
        if change.error:
            return change.error
        counted = was_completed or payment.status == "completed"
        became_fully_paid = counted and invoice.is_settled and invoice.status != "cancelled"

        if not safe_commit("update_payment", {"payment_id": payment_id, "user_id": user_id}):
            return {
                "success": False,
                "message": "Could not update payment due to a database error",
                "error": "database_error",
            }

        if payment.status == "refunded" and previous_status != "refunded":
            from app.utils.invoice_events import emit_payment_event

            emit_payment_event(WebhookEvent.PAYMENT_REFUNDED.value, payment)

        if became_fully_paid:
            from app.utils.invoice_events import emit_invoice_event

            emit_invoice_event(WebhookEvent.INVOICE_PAID.value, invoice, payment_id=payment.id)

        return {"success": True, "message": "Payment updated successfully", "payment": payment}

    def delete_payment(self, payment_id: int, user_id: int) -> Dict[str, Any]:
        """
        Delete a payment.

        Returns:
            dict with 'success' and 'message' keys
        """
        payment = self.payment_repo.get_by_id(payment_id)
        if not payment:
            return {"success": False, "message": "Payment not found", "error": "not_found"}

        invoice = payment.invoice
        lock_payment(payment)
        draw_error = prepayment_draw_error(payment)
        if draw_error:
            return {"success": False, "message": draw_error, "error": "prepayment_draw"}
        rows = self.payment_rows(invoice)
        db.session.delete(payment)
        change = self.apply_payment_change(invoice, rows_before=rows, actor_id=user_id)
        if change.error:
            return change.error

        if not safe_commit("delete_payment", {"payment_id": payment_id, "user_id": user_id}):
            return {
                "success": False,
                "message": "Could not delete payment due to a database error",
                "error": "database_error",
            }

        return {"success": True, "message": "Payment deleted successfully"}

    def change_in_bulk(
        self, payment_ids: List[int], user_id: int, is_admin: bool, new_status: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Give several payments a new status, or delete them when none is given.

        Every invoice is handled on its own: when it cannot be changed, its payments stay as they were and
        the others go through.

        Returns:
            dict with 'success' (False: the database saved nothing), the numbers of payments 'changed',
            'no_permission', 'other_currency', 'from_prepayment' and 'failed', and the messages 'errors' and
            'warnings'
        """
        result: Dict[str, Any] = {"success": True, "errors": [], "warnings": []}
        result.update(changed=0, no_permission=0, other_currency=0, from_prepayment=0, failed=0)
        # In the order of the invoices: two bulk actions that hold the same ones must not wait for each other
        payments = self.payment_repo.get_with_invoices(payment_ids)
        draws = {payment.id for payment in payments if payment.is_prepayment_draw}
        groups = [(invoice, [row.id for row in rows]) for invoice, rows in groupby(payments, attrgetter("invoice"))]
        for invoice, chosen in groups:
            if not is_admin and invoice.created_by != user_id:
                result["no_permission"] += len(chosen)
                continue
            result["from_prepayment"] += len(draws.intersection(chosen))
            chosen = [payment_id for payment_id in chosen if payment_id not in draws]
            if not chosen:
                continue
            try:
                changed, other_currency, change = self._change_in_savepoint(invoice, chosen, user_id, new_status)
            except Exception:
                logging.getLogger(__name__).exception("Payments %s were not changed in bulk", chosen)
                result["failed"] += len(chosen)
                continue
            result["changed"] += changed
            result["other_currency"] += other_currency
            result["warnings"].extend(change.warnings)
            if change.error:
                result["errors"].append(change.error["message"])

        if result["changed"] and not safe_commit("change_payments_in_bulk", {"count": result["changed"]}):
            result["success"] = False
        return result

    def _change_in_savepoint(
        self, invoice: Invoice, payment_ids: List[int], user_id: int, new_status: Optional[str]
    ) -> Tuple[int, int, PaymentChange]:
        """Change payments of one invoice: how many are changed, how many left out because of their currency."""
        with db.session.begin_nested() as savepoint:
            lock_invoice(invoice)
            payments = self.payment_repo.get_as_saved(invoice.id, payment_ids)
            accepted = [
                payment
                for payment in payments
                if not new_status or not payment_update_error(payment, payment.amount, payment.currency, new_status)
            ]
            rows = self.payment_rows(invoice)
            for payment in accepted:
                if new_status:
                    payment.status = new_status
                else:
                    db.session.delete(payment)
            change = self.apply_payment_change(
                invoice, rows_before=rows, actor_id=user_id, rollback_on_number_error=False
            )
            if change.error:
                savepoint.rollback()
        return 0 if change.error else len(accepted), len(payments) - len(accepted), change

    @staticmethod
    def gateway_refund_error(payment: Payment) -> Optional[str]:
        """Why the provider cannot refund this payment, or None: it can return only the amount that it took."""
        taken = PaymentTransaction.query.filter_by(transaction_id=payment.gateway_transaction_id).first()
        recorded = payment.amount, payment_currency(payment.currency, payment.invoice)
        if not taken or (taken.amount, taken.currency.upper()) == recorded:
            return None
        return _(
            "The provider took %(taken)s, but the payment is recorded as %(recorded)s. Return the money in your "
            "account at the provider, then change the status of this payment to refunded.",
            taken=f"{taken.amount} {taken.currency.upper()}",
            recorded=f"{recorded[0]} {recorded[1]}",
        )
