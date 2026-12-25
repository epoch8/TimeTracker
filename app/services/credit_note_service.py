"""Credit Note Service — Phase 3.

Provides high-level operations for creating, issuing, and querying credit notes.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from flask_babel import gettext as _

from app import db
from app.utils.invoice_currency import line_amount, round_money

MAX_AMOUNT = Decimal("99999999.99")  # what the Numeric(10, 2) columns hold


class CreditNoteError(ValueError):
    """The credit note cannot be made or issued; the text is shown to the user, the caller rolls back."""


class CreditNoteService:
    """Business logic for credit notes."""

    # ------------------------------------------------------------------
    # Creation helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _make_credit_note(invoice: Any, user_id: int, reason: Optional[str] = None) -> Any:
        """Create a bare (not-yet-committed) CreditNote linked to *invoice*."""
        from app.models.payments import CreditNote
        from app.utils.invoice_numbering import allocate_next_credit_note_number

        credit_number = allocate_next_credit_note_number()
        cn = CreditNote(
            invoice_id=invoice.id,
            credit_number=credit_number,
            amount=Decimal("0"),
            reason=reason or "",
            created_by=user_id,
            status="draft",
            currency_code=getattr(invoice, "currency_code", "EUR") or "EUR",
            tax_rate=getattr(invoice, "tax_rate", Decimal("0")) or Decimal("0"),
            vat_category=getattr(invoice, "vat_category", None),
            notes=reason,
        )
        return cn

    @classmethod
    def parse_amount(cls, value: Any) -> Decimal:
        """Return *value* rounded to the cent; raise CreditNoteError unless it is positive and fits the column."""
        try:
            number = Decimal(str(value))
        except InvalidOperation as exc:
            raise CreditNoteError(_("Invalid amount.")) from exc
        # copy_abs, because abs() raises Overflow for a number like 1e1000000
        if not number.is_finite() or number.copy_abs() > MAX_AMOUNT or round_money(number) <= 0:
            raise CreditNoteError(_("Invalid amount."))
        return round_money(number)

    @staticmethod
    def _check_full_credit(invoice: Any) -> None:
        """Raise CreditNoteError when a full credit would not give back exactly what *invoice* still bills."""
        if invoice.status == "cancelled":
            raise CreditNoteError(_("This invoice is cancelled, so it cannot be credited in full."))
        if invoice.credits.first():
            raise CreditNoteError(
                _("This invoice already has a credit note. Credit the rest with a note for a fixed amount.")
            )
        if invoice.total_amount < 0:
            raise CreditNoteError(_("The total of this invoice is less than zero, so it cannot be credited in full."))

    @classmethod
    def _full_credit_items(cls, cn: Any, invoice: Any) -> List[Any]:
        """Build a line of *cn* for everything *invoice* bills: its lines, extra goods, expenses and discount."""
        from app.models.payments import CreditNoteItem

        items = []
        for line in sorted(invoice.items, key=lambda x: x.position or 0):
            item = CreditNoteItem(
                credit_note_id=cn.id,
                description=line.description,
                quantity=line.quantity,
                unit_price=line.unit_price,
                tax_rate=line.tax_rate,
                vat_category=line.vat_category,
                discount_percent=line.discount_percent,
                discount_amount=line.discount_amount,
                invoice_item_id=line.id,
            )
            item.total_amount = line_amount(line, invoice.fx_rates)
            items.append(item)
        for good in invoice.extra_goods:
            item = CreditNoteItem(cn.id, good.name, good.quantity, good.unit_price)
            item.total_amount = good.total_amount
            items.append(item)
        for expense in invoice.billed_expenses():
            items.append(CreditNoteItem(cn.id, expense.title, 1, expense.total_amount))
        items += cls._discount_items(cn, invoice, items)
        for position, item in enumerate(items):
            item.position = position
        return items

    @classmethod
    def _discount_items(cls, cn: Any, invoice: Any, items: List[Any]) -> List[Any]:
        """Build the invoice discount as one negative line per tax rate, split as in Invoice.calculate_totals.

        The line of the largest amount takes the rounding difference, so that the saved lines add up
        to the rounded subtotal.
        """
        from app.models.payments import CreditNoteItem

        net = sum((item.total_amount for item in items), Decimal("0"))
        discount = invoice.discount_amount or net * (invoice.discount_percent or 0) / 100
        if not items or not discount:
            return []

        groups: Dict[Tuple[str, Decimal], Decimal] = {}
        for item in items:
            category = (item.vat_category or invoice.vat_category or "S").upper()
            rate = item.tax_rate if item.tax_rate is not None else invoice.tax_rate
            groups[category, rate] = groups.get((category, rate), Decimal("0")) + item.total_amount

        rest = round_money(net - discount) - sum(round_money(item.total_amount) for item in items)
        parts = []
        *smaller, (largest, _amount) = sorted(groups.items(), key=lambda group: abs(group[1]))
        for key, amount in smaller:
            part = -round_money(amount * discount / net) if net else Decimal("0")
            parts.append((key, part))
            rest -= part
        parts.append((largest, rest))
        return [
            CreditNoteItem(cn.id, _("Discount"), 1, part, tax_rate=rate, vat_category=category)
            for (category, rate), part in parts
            if part
        ]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @classmethod
    def create_full_credit(
        cls, invoice: Any, user_id: int, reason: Optional[str] = None, auto_issue: bool = True
    ) -> Any:
        """Create a full credit note for *invoice*: everything it bills, for the amount it bills.

        When *auto_issue* is True (default) the credit note is immediately issued and
        the invoice status is set to 'cancelled' because the credit covers the full amount.

        Raises CreditNoteError when the invoice cannot be credited in full.
        """
        from app.services.payment_service import lock_invoice

        lock_invoice(invoice)
        cls._check_full_credit(invoice)
        cn = cls._make_credit_note(invoice, user_id, reason)
        db.session.add(cn)
        db.session.flush()  # get cn.id

        db.session.add_all(cls._full_credit_items(cn, invoice))
        # The totals the client was billed, not a second calculation that could round differently
        cn.subtotal = invoice.subtotal
        cn.tax_amount = invoice.tax_amount
        cn.total_amount = cn.amount = invoice.total_amount
        db.session.flush()

        if auto_issue:
            from app.services import InvoiceService

            # Cancel first: once the note is issued nothing is left to settle, and the invoice would look
            # paid or overpaid while it is being cancelled. force: also when it is paid.
            result = InvoiceService().transition_status(invoice, "cancelled", actor_id=user_id, force=True)
            if not result.get("success"):
                raise CreditNoteError(result.get("message") or "Could not cancel the invoice")
            cls.issue_credit_note(cn, actor_id=user_id)

        db.session.commit()
        cls._emit_created(cn)
        return cn

    @classmethod
    def create_partial_credit(
        cls,
        invoice: Any,
        user_id: int,
        item_specs: List[Dict[str, Any]],
        reason: Optional[str] = None,
        auto_issue: bool = False,
    ) -> Any:
        """Create a partial credit note for selected lines.

        *item_specs* is a list of dicts with keys:
          - ``invoice_item_id`` (int): source line item id
          - ``quantity`` (Decimal|float|str): quantity to credit (defaults to full line qty)
        """
        from app.models.invoice import InvoiceItem
        from app.models.payments import CreditNoteItem

        cn = cls._make_credit_note(invoice, user_id, reason)
        db.session.add(cn)
        db.session.flush()

        spec_map: Dict[int, Decimal] = {}
        for spec in item_specs:
            iid = int(spec["invoice_item_id"])
            qty = Decimal(str(spec.get("quantity", 0)))
            spec_map[iid] = qty

        line_items = invoice.items.all() if hasattr(invoice.items, "all") else list(invoice.items or [])
        for pos, item in enumerate(sorted(line_items, key=lambda x: getattr(x, "position", 0))):
            if item.id not in spec_map:
                continue
            qty = spec_map[item.id] or Decimal(str(item.quantity or 1))
            cni = CreditNoteItem(
                credit_note_id=cn.id,
                description=item.description,
                quantity=qty,
                unit_price=Decimal(str(item.unit_price or 0)),
                tax_rate=item.tax_rate,
                vat_category=item.vat_category,
                discount_percent=item.discount_percent,
                discount_amount=item.discount_amount,
                position=pos,
                invoice_item_id=item.id,
            )
            db.session.add(cni)

        db.session.flush()
        cn.calculate_totals()

        if auto_issue:
            cls.issue_credit_note(cn, actor_id=user_id)

        db.session.commit()
        cls._emit_created(cn)
        return cn

    @classmethod
    def create_amount_credit(
        cls,
        invoice: Any,
        user_id: int,
        amount: Any,
        reason: Optional[str] = None,
        description: Optional[str] = None,
        auto_issue: bool = False,
    ) -> Any:
        """Create a free-form single-line credit note for a given *amount*.

        Raises CreditNoteError when *amount* is not a positive number that the amount columns can hold.
        """
        from app.models.payments import CreditNoteItem

        amount = cls.parse_amount(amount)
        cn = cls._make_credit_note(invoice, user_id, reason)
        # Free-form amount is the total credit against outstanding (tax included /
        # no extra VAT layer), so keep tax_rate at 0 for this mode.
        cn.amount = amount
        cn.tax_rate = Decimal("0")
        db.session.add(cn)
        db.session.flush()

        cni = CreditNoteItem(
            credit_note_id=cn.id,
            description=description or reason or "Credit",
            quantity=Decimal("1"),
            unit_price=amount,
            tax_rate=Decimal("0"),
            vat_category=cn.vat_category,
            position=0,
        )
        db.session.add(cni)
        db.session.flush()

        cn.calculate_totals()

        if auto_issue:
            cls.issue_credit_note(cn, actor_id=user_id)

        db.session.commit()
        cls._emit_created(cn)
        return cn

    @staticmethod
    def _emit_created(cn: Any) -> None:
        try:
            from app.constants import WebhookEvent
            from app.utils.invoice_events import emit_credit_note_event

            emit_credit_note_event(WebhookEvent.CREDIT_NOTE_CREATED.value, cn)
        except Exception:
            pass

    @staticmethod
    def issue_credit_note(cn: Any, actor_id: Optional[int] = None) -> None:
        """Issue a credit note: from now on it reduces what is owed. The caller commits.

        With money already received the invoice may be settled by it and becomes paid, the same as when the
        payment comes after the note. ``actor_id``: who issues it, by default the person who made it.
        """
        from app.services.payment_service import lock_invoice

        invoice = cn.invoice
        lock_invoice(invoice)
        if invoice.status == "draft":
            raise CreditNoteError(_("A credit note for a draft invoice cannot be issued"))
        cn.status = "issued"
        if not cn.issue_date:
            cn.issue_date = date.today()
        CreditNoteService._apply_credit_change(invoice, actor_id or cn.created_by)

    @staticmethod
    def change_amount(cn: Any, amount: Decimal, actor_id: Optional[int] = None) -> None:
        """Change how much a credit note is for, its line and totals included. The caller commits.

        A note made from the lines of the invoice credits what they say, so only its own total is accepted.
        """
        from app.services.payment_service import lock_invoice

        amount = CreditNoteService.parse_amount(amount)
        lock_invoice(cn.invoice)
        cn.amount = amount
        lines = cn.items.all()  # none on a note made before notes had lines: it has only an amount
        if len(lines) > 1 or any(line.invoice_item_id for line in lines):
            if amount != cn.total_amount:
                raise CreditNoteError(
                    _("The amount of this credit note comes from the invoice lines. Delete it and create a new one.")
                )
        elif lines:
            lines[0].unit_price = lines[0].total_amount = amount
            cn.calculate_totals()
        if cn.is_issued:
            CreditNoteService._apply_credit_change(cn.invoice, actor_id)

    @staticmethod
    def delete_credit_note(cn: Any, actor_id: Optional[int] = None) -> None:
        """Delete a credit note: if it was issued, its amount is owed again. The caller commits."""
        from app.services.payment_service import lock_invoice

        invoice = cn.invoice
        lock_invoice(invoice)
        counted = cn.is_issued
        db.session.delete(cn)
        if counted:
            CreditNoteService._apply_credit_change(invoice, actor_id)

    @staticmethod
    def _apply_credit_change(invoice: Any, actor_id: Optional[int]) -> None:
        """Bring the invoice in line with its issued credit notes after one was added, changed or deleted.

        A paid invoice is reopened when something is owed again. One with money received becomes paid when
        nothing is, the same as when the payment comes after the note. What is now paid too much goes back to
        the prepayment that the invoice was paid from.
        """
        from app.services.invoice_prepayment_service import InvoicePrepaymentService
        from app.services.payment_service import mark_paid_when_settled

        db.session.flush()
        InvoicePrepaymentService().return_surplus(invoice, actor_id)
        invoice.update_payment_status()
        if invoice.status == "paid" and not invoice.is_settled:
            invoice.status = "sent"
        change = mark_paid_when_settled(invoice, actor_id=actor_id)
        if change.error:
            raise CreditNoteError(change.error["message"])

    @staticmethod
    def recalculate_invoice_outstanding(invoice: Any) -> None:
        """Recompute invoice outstanding_amount (triggers existing property; nothing to store)."""
        # The outstanding_amount property on Invoice already sums credits dynamically.
        # This is a no-op hook for callers that want explicit recalculation semantics.
        _ = invoice.outstanding_amount

    @staticmethod
    def get_credits_for_invoice(invoice_id: int) -> List[Any]:
        from app.models.payments import CreditNote

        return CreditNote.query.filter_by(invoice_id=invoice_id).order_by(CreditNote.created_at.desc()).all()
