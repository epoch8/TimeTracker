"""
Repository for prepayments of clients and what is left of them.
"""

from datetime import date
from decimal import Decimal
from typing import Dict, Iterable, List, Optional

from sqlalchemy.orm import joinedload

from app import db
from app.models import Invoice, Payment, Prepayment, PrepaymentReceipt
from app.models.prepayment import REFUND
from app.repositories.base_repository import BaseRepository
from app.utils.invoice_currency import round_money


class PrepaymentRepository(BaseRepository[Prepayment]):
    """Repository for prepayments and the money received for them"""

    # A receipt adds to a prepayment, money returned to the client takes from it
    SIGNED_AMOUNT = db.case(
        (PrepaymentReceipt.kind == REFUND, -PrepaymentReceipt.amount), else_=PrepaymentReceipt.amount
    )

    def __init__(self):
        super().__init__(Prepayment)

    def balances(self, prepayment_ids: Iterable[int]) -> Dict[int, Decimal]:
        """What is left of each prepayment: received, less returned to the client, less paid for invoices.

        The only place where it is calculated, except the client's own page: there it is the sum of the rows shown.
        A payment that was given back to the prepayment is not completed.
        """
        received = db.select(db.func.coalesce(db.func.sum(self.SIGNED_AMOUNT), 0)).where(
            PrepaymentReceipt.prepayment_id == Prepayment.id
        )
        paid = db.select(db.func.coalesce(db.func.sum(Payment.amount), 0)).where(
            Payment.prepayment_id == Prepayment.id, Payment.status == "completed"
        )
        rows = db.session.query(Prepayment.id, received.scalar_subquery(), paid.scalar_subquery()).filter(
            Prepayment.id.in_(list(prepayment_ids))
        )
        return {row_id: round_money(Decimal(plus) - Decimal(minus)) for row_id, plus, minus in rows}

    def owed_on_drafts(self, prepayment_ids: Iterable[int]) -> Dict[int, Decimal]:
        """What the drafts that are to be paid from each of these prepayments ask for; without those that have none.

        The same as ``Invoice.outstanding_amount``: a draft has no issued credit notes.
        """
        owed = Invoice.total_amount + db.func.coalesce(Invoice.late_fee_amount, 0)
        owed = owed - db.func.coalesce(Invoice.amount_paid, 0)
        rows = (
            db.session.query(Invoice.prepayment_id, db.func.sum(owed))
            .filter(Invoice.prepayment_id.in_(list(prepayment_ids)), Invoice.status == "draft", owed > 0)
            .group_by(Invoice.prepayment_id)
        )
        return {prepayment_id: round_money(Decimal(amount)) for prepayment_id, amount in rows}

    def received_since(self, day: date) -> Dict[str, Decimal]:
        """Money received for prepayments from this day on, less money returned, by currency."""
        rows = (
            db.session.query(Prepayment.currency_code, db.func.sum(self.SIGNED_AMOUNT))
            .join(PrepaymentReceipt, PrepaymentReceipt.prepayment_id == Prepayment.id)
            .filter(PrepaymentReceipt.received_on >= day)
            .group_by(Prepayment.currency_code)
            .order_by(Prepayment.currency_code)
        )
        return {currency: Decimal(amount) for currency, amount in rows if amount}

    def of_client(self, client_id: int, currency: Optional[str] = None) -> List[Prepayment]:
        """Prepayments of a client, the one for all projects first; all of them or those in one currency."""
        query = Prepayment.query.filter_by(client_id=client_id)
        if currency:
            query = query.filter_by(currency_code=currency)
        return query.order_by(Prepayment.project_id.isnot(None), Prepayment.currency_code, Prepayment.id).all()

    def exists(self, **owner: int) -> bool:
        """Whether there is a prepayment with this ``client_id`` or ``project_id``."""
        return db.session.query(Prepayment.query.filter_by(**owner).exists()).scalar()

    def has_receipts(self, client_id: int) -> bool:
        """Whether any money is recorded for the prepayments of a client."""
        rows = PrepaymentReceipt.query.join(Prepayment).filter(Prepayment.client_id == client_id)
        return db.session.query(rows.exists()).scalar()

    def get_receipt(self, prepayment_id: int, receipt_id: int) -> Optional[PrepaymentReceipt]:
        """A receipt of this prepayment as it is saved now, or None."""
        query = PrepaymentReceipt.query.filter_by(prepayment_id=prepayment_id, id=receipt_id)
        return query.populate_existing().first()

    def has_receipt(self, prepayment_id: int, kind: str, day: date, amount: Decimal, reference: Optional[str]) -> bool:
        """Whether the same money is recorded already."""
        same = PrepaymentReceipt.query.filter_by(
            prepayment_id=prepayment_id, kind=kind, received_on=day, amount=amount, reference=reference
        )
        return db.session.query(same.exists()).scalar()

    def is_unused(self, prepayment_id: int) -> bool:
        """Whether nothing refers to the prepayment: no receipt and no payment, not even one given back."""
        rows = [model.query.filter_by(prepayment_id=prepayment_id) for model in (PrepaymentReceipt, Payment)]
        return not db.session.query(db.or_(*(query.exists() for query in rows))).scalar()

    def forget_choice(self, prepayment_id: int) -> None:
        """The prepayment is deleted: no draft is to be paid from it. SQLite gives its number to the next one."""
        Invoice.query.filter_by(prepayment_id=prepayment_id).update({"prepayment_id": None})

    def paid_invoices(self, prepayment_ids: Iterable[int]) -> List[Payment]:
        """What is paid from these prepayments now, with the invoices, the latest first; without what was given back."""
        query = Payment.query.filter(Payment.prepayment_id.in_(list(prepayment_ids)), Payment.status == "completed")
        return query.options(joinedload(Payment.invoice)).order_by(Payment.payment_date.desc(), Payment.id.desc()).all()

    def drawn_amounts(self, invoice_ids: Iterable[int]) -> Dict[int, Decimal]:
        """``Invoice.prepaid_amount`` of many invoices in one query, by id; only those with something paid so."""
        rows = (
            db.session.query(Payment.invoice_id, db.func.sum(Payment.amount))
            .filter(Payment.invoice_id.in_(list(invoice_ids)), Payment.from_prepayment())
            .group_by(Payment.invoice_id)
        )
        return {invoice_id: amount for invoice_id, amount in rows}

    def draws(self, invoice_id: int) -> List[Payment]:
        """What the invoice is paid from a prepayment now, the oldest first; without what was given back."""
        query = Payment.query.filter_by(invoice_id=invoice_id).filter(Payment.from_prepayment())
        return query.order_by(Payment.id).all()

    def later_paid_invoice(self, prepayment_id: int, invoice_id: int) -> Optional[Invoice]:
        """Return the last other invoice paid from the prepayment that was first paid from it after this one."""
        first = db.func.min(Payment.id)
        this_one = db.select(first).where(Payment.prepayment_id == prepayment_id, Payment.invoice_id == invoice_id)
        completed = db.func.max(db.case((Payment.status == "completed", 1), else_=0))
        later = (
            db.session.query(Payment.invoice_id)
            .filter(Payment.prepayment_id == prepayment_id, Payment.invoice_id != invoice_id)
            .group_by(Payment.invoice_id)
            .having(first > this_one.scalar_subquery(), completed == 1)
            .order_by(first.desc())
            .first()
        )
        return db.session.get(Invoice, later.invoice_id) if later else None
