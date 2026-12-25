"""
Repository for invoice data access operations.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Query, joinedload

from app import db
from app.constants import SETTLED_PAYMENT_STATUSES, InvoiceStatus, PaymentStatus
from app.models import Client, CreditNote, Expense, ExtraGood, Invoice, InvoiceTimeLink, Project, ProjectCost, TimeEntry
from app.repositories.base_repository import BaseRepository


class InvoiceRepository(BaseRepository[Invoice]):
    """Repository for invoice operations"""

    def __init__(self):
        super().__init__(Invoice)

    def get_by_project(self, project_id: int, include_relations: bool = False) -> List[Invoice]:
        """Get invoices for a project"""
        query = self.model.query.filter_by(project_id=project_id)

        if include_relations:
            query = query.options(joinedload(Invoice.project), joinedload(Invoice.client))

        return query.order_by(Invoice.issue_date.desc()).all()

    def get_by_client(
        self, client_id: int, status: Optional[str] = None, include_relations: bool = False
    ) -> List[Invoice]:
        """Get invoices for a client"""
        query = self.model.query.filter_by(client_id=client_id)

        if status:
            query = query.filter_by(status=status)

        if include_relations:
            query = query.options(joinedload(Invoice.project), joinedload(Invoice.client))

        return query.order_by(Invoice.issue_date.desc()).all()

    def query_by_client(self, client_id: int, statuses: Iterable[str]) -> Query:
        """Query of a client's invoices in any of the statuses, in no particular order"""
        return self.query().filter(Invoice.client_id == client_id, Invoice.status.in_(statuses))

    def get_by_status(self, status: str, include_relations: bool = False) -> List[Invoice]:
        """Get invoices by status"""
        query = self.model.query.filter_by(status=status)

        if include_relations:
            query = query.options(joinedload(Invoice.project), joinedload(Invoice.client))

        return query.order_by(Invoice.issue_date.desc()).all()

    def get_overdue(self, include_relations: bool = False) -> List[Invoice]:
        """Get overdue invoices (past due, not fully paid)."""
        today = date.today()
        # PARTIALLY_PAID lives on PaymentStatus, not InvoiceStatus (lifecycle).
        # Treat sent/issued/overdue invoices that are still unpaid or partially paid.
        query = self.model.query.filter(
            Invoice.due_date < today,
            Invoice.status.in_(
                [
                    InvoiceStatus.SENT.value,
                    InvoiceStatus.ISSUED.value,
                    InvoiceStatus.OVERDUE.value,
                ]
            ),
            Invoice.payment_status.in_(
                [
                    PaymentStatus.UNPAID.value,
                    PaymentStatus.PARTIALLY_PAID.value,
                ]
            ),
        )

        if include_relations:
            query = query.options(joinedload(Invoice.project), joinedload(Invoice.client))

        return query.order_by(Invoice.due_date).all()

    def get_with_relations(self, invoice_id: int) -> Optional[Invoice]:
        """Get invoice with all relations loaded"""
        return self.model.query.options(joinedload(Invoice.project), joinedload(Invoice.client)).get(invoice_id)

    def billed_project_ids(self, invoice: Invoice) -> Set[Optional[int]]:
        """Projects whose work, expenses, costs and goods the invoice bills, with its own project.

        None is in the set for hours that are recorded for the client without a project.
        """
        ids = {invoice.project_id}
        hours = db.session.query(TimeEntry.project_id).join(InvoiceTimeLink)
        ids.update(
            project_id
            for (project_id,) in hours.filter(
                InvoiceTimeLink.invoice_id == invoice.id, InvoiceTimeLink.released_at.is_(None)
            ).distinct()
        )
        for model in (Expense, ProjectCost, ExtraGood):
            rows = db.session.query(model.project_id).filter(
                model.invoice_id == invoice.id, model.project_id.isnot(None)
            )
            ids.update(project_id for (project_id,) in rows.distinct())
        return ids

    def has_costs(self, invoice: Invoice) -> bool:
        """Whether the invoice bills more than work: expenses, project costs or goods."""
        rows = [model.query.filter_by(invoice_id=invoice.id) for model in (Expense, ProjectCost, ExtraGood)]
        return db.session.query(db.or_(*(query.exists() for query in rows))).scalar()

    def generate_invoice_number(self) -> str:
        """Generate a unique invoice number"""
        return Invoice.generate_invoice_number()

    def mark_as_sent(self, invoice_id: int) -> Optional[Invoice]:
        """Mark an invoice as sent"""
        invoice = self.get_by_id(invoice_id)
        if invoice:
            from app.utils.billing_entities import give_settings_number

            give_settings_number(invoice, InvoiceStatus.SENT.value)
            invoice.status = InvoiceStatus.SENT.value
            return invoice
        return None

    def mark_as_paid(
        self,
        invoice_id: int,
        payment_date: Optional[date] = None,
        payment_method: Optional[str] = None,
        payment_reference: Optional[str] = None,
    ) -> Optional[Invoice]:
        """Mark an invoice as paid"""
        invoice = self.get_by_id(invoice_id)
        if invoice:
            from app.utils.billing_entities import give_settings_number

            give_settings_number(invoice, InvoiceStatus.PAID.value)
            invoice.status = InvoiceStatus.PAID.value
            invoice.payment_status = PaymentStatus.FULLY_PAID.value
            invoice.payment_date = payment_date or date.today()
            invoice.payment_method = payment_method
            invoice.payment_reference = payment_reference
            invoice.amount_paid = invoice.total_amount
            return invoice
        return None

    def get_other_open_emails(self, client: Client) -> List[Tuple[str, int]]:
        """Addresses of open invoices that differ from the client's, each with the number of invoices"""
        open_statuses = (InvoiceStatus.ISSUED.value, InvoiceStatus.SENT.value, InvoiceStatus.OVERDUE.value)
        return (
            db.session.query(Invoice.client_email, func.count(Invoice.id))
            .filter(
                Invoice.client_id == client.id,
                Invoice.status.in_(open_statuses),
                Invoice.payment_status.notin_(SETTLED_PAYMENT_STATUSES),
                Invoice.client_email != "",
                func.lower(Invoice.client_email) != (client.email or "").lower(),
            )
            .group_by(Invoice.client_email)
            .order_by(Invoice.client_email)
            .all()
        )

    def get_amounts_owed(self, invoices: Iterable[Invoice]) -> Dict[int, Decimal]:
        """What is owed on each open invoice, by id: ``outstanding_amount``, with all credit notes in one query

        Only open invoices: money overpaid on one does not reduce what is owed on another.
        """
        owed = {
            inv.id: inv.total_amount + (inv.late_fee_amount or 0) - (inv.amount_paid or 0)
            for inv in invoices
            if not inv.is_settled
        }
        if owed:
            for note in CreditNote.query.filter(CreditNote.invoice_id.in_(owed)):
                if note.is_issued:
                    owed[note.invoice_id] -= note.amount
        return owed

    def lock(self, invoice: Invoice) -> None:
        """Hold the invoice until the transaction ends, and read what others saved to it meanwhile.

        Of two payments at the same moment the second waits for the first and counts it.
        """
        # A line just added holds the row too: wait for it here, not later with the counter of numbers held
        db.session.execute(db.select(Invoice.id).where(Invoice.id == invoice.id).with_for_update())
        self.hold(invoice)
        db.session.refresh(invoice)
        CreditNote.query.filter_by(invoice_id=invoice.id).populate_existing().all()  # they count in what is owed
