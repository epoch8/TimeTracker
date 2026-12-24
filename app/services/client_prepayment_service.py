"""Prepaid money as its client sees it in the portal.

The pages get only what is copied into the rows here: the records themselves have internal notes, and say who made them.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Dict, Iterable, List, Optional, Tuple

from app.models import Client, Invoice, Payment, PrepaymentReceipt, Settings
from app.repositories.prepayment_repository import PrepaymentRepository
from app.services.client_visibility import is_invoice_visible, portal_sections
from app.utils.billing_entities import module_on_by_settings


@dataclass(frozen=True)
class StatementRow:
    """Money that came to a prepayment, or that left it: then the amount is below zero."""

    kind: str  # "receipt", "refund" or "invoice"
    day: date
    amount: Decimal
    # Money received or returned; the original amount when it was in another currency
    original_amount: Optional[Decimal] = None
    original_currency: Optional[str] = None
    exchange_rate: Optional[str] = None
    payer: Optional[str] = None
    reference: Optional[str] = None
    # The invoice that was paid; the id only when the client can open it
    invoice_number: Optional[str] = None
    invoice_date: Optional[date] = None
    invoice_id: Optional[int] = None
    left_after: Optional[Decimal] = None  # what its PDF says was left


@dataclass(frozen=True)
class Statement:
    """One prepayment. ``rows``: the latest first; they add up to ``left``."""

    currency: str
    project_name: Optional[str]  # None: for all projects
    rows: List[StatementRow]

    @property
    def left(self) -> Decimal:
        """What is left. Not read on its own: a payment saved between two reads would not be in both."""
        return sum((row.amount for row in self.rows), Decimal("0"))

    @property
    def last_invoice(self) -> Optional[StatementRow]:
        """The invoice after which this is left. None when something else came later or was corrected since."""
        last = self.rows[0]
        return last if last.left_after == self.left else None

    def total(self, kind: str) -> Decimal:
        """Sum of the rows of one kind."""
        return sum((row.amount for row in self.rows if row.kind == kind), Decimal("0"))


class ClientPrepaymentService:
    """The prepayments of one client, without anything that is not for the client."""

    def __init__(self, client: Client) -> None:
        self.client = client
        self.prepayments = PrepaymentRepository()

    def _is_module_on(self) -> bool:
        # Not is_module_enabled: with the login of a client no user is signed in
        return module_on_by_settings("prepayments", Settings.query.first())

    def has_statement(self) -> bool:
        """Whether ``statements`` has anything to show, for the menu."""
        return self._is_module_on() and self.prepayments.has_receipts(self.client.id)

    def statements(self) -> List[Statement]:
        """Each prepayment with its money, the one for all projects first; nothing with the module switched off."""
        if not self._is_module_on():
            return []
        prepayments = [row for row in self.prepayments.of_client(self.client.id) if row.receipts]
        rows: Dict[int, List[Tuple[date, datetime, StatementRow]]] = defaultdict(list)
        for prepayment in prepayments:
            for receipt in prepayment.receipts:
                rows[prepayment.id].append((receipt.received_on, receipt.created_at, self._receipt_row(receipt)))
        opens_invoices = "invoices" in portal_sections(self.client)
        for payment in self.prepayments.paid_invoices(row.id for row in prepayments):
            row = self._invoice_row(payment, opens_invoices)
            rows[payment.prepayment_id].append((payment.payment_date, payment.created_at, row))
        return [
            Statement(
                currency=prepayment.currency_code,
                project_name=prepayment.project.name if prepayment.project else None,
                rows=[row for _, _, row in sorted(rows[prepayment.id], key=lambda line: line[:2], reverse=True)],
            )
            for prepayment in prepayments
        ]

    def prepaid_amounts(self, invoices: Iterable[Invoice]) -> Dict[int, Decimal]:
        """What of each invoice is paid from a prepayment, by id.

        Also while the section is closed: it says how the invoice was paid, not what is left.
        """
        return self.prepayments.drawn_amounts(invoice.id for invoice in invoices)

    @staticmethod
    def _receipt_row(receipt: PrepaymentReceipt) -> StatementRow:
        return StatementRow(
            kind=receipt.kind,
            day=receipt.received_on,
            amount=receipt.signed_amount,
            original_amount=receipt.original_amount,
            original_currency=receipt.original_currency,
            exchange_rate=receipt.exchange_rate_text,
            payer=receipt.client_entity.label if receipt.client_entity else None,
            reference=receipt.reference,
        )

    def _invoice_row(self, payment: Payment, opens_invoices: bool) -> StatementRow:
        invoice = payment.invoice
        is_visible = is_invoice_visible(invoice, self.client.id)  # otherwise only the amount: the rows still add up
        return StatementRow(
            kind="invoice",
            day=payment.payment_date,
            amount=-payment.amount,
            invoice_number=invoice.display_number if is_visible else None,
            invoice_date=invoice.issue_date if is_visible else None,
            invoice_id=invoice.id if is_visible and opens_invoices else None,
            left_after=invoice.prepayment_balance_after if is_visible else None,
        )
