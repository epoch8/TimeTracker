"""
Repository for payment data access operations.
"""

from datetime import date
from decimal import Decimal
from typing import Any, List, Optional, Sequence

from sqlalchemy import func, literal_column
from sqlalchemy.orm import joinedload

from app import db
from app.models import Invoice, Payment, TimeEntry
from app.repositories.base_repository import BaseRepository


class PaymentRepository(BaseRepository[Payment]):
    """Repository for payment operations"""

    def __init__(self):
        super().__init__(Payment)

    def get_by_invoice(self, invoice_id: int, include_relations: bool = False) -> List[Payment]:
        """Get payments for an invoice"""
        query = self.model.query.filter_by(invoice_id=invoice_id)

        if include_relations:
            query = query.options(joinedload(Payment.receiver))

        return query.order_by(Payment.payment_date.desc()).all()

    def get_by_date_range(self, start_date: date, end_date: date, include_relations: bool = False) -> List[Payment]:
        """Get payments within a date range"""
        query = self.model.query.filter(Payment.payment_date >= start_date, Payment.payment_date <= end_date)

        if include_relations:
            query = query.options(
                joinedload(Payment.receiver), joinedload(Payment.invoice) if hasattr(Payment, "invoice") else query
            )

        return query.order_by(Payment.payment_date.desc()).all()

    def get_by_status(self, status: str, include_relations: bool = False) -> List[Payment]:
        """Get payments by status"""
        query = self.model.query.filter_by(status=status)

        if include_relations:
            query = query.options(joinedload(Payment.receiver))

        return query.order_by(Payment.payment_date.desc()).all()

    def get_total_amount(
        self,
        invoice_id: Optional[int] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        status: Optional[str] = None,
    ) -> Decimal:
        """Get total payment amount"""
        query = db.session.query(func.sum(Payment.amount))

        if invoice_id:
            query = query.filter_by(invoice_id=invoice_id)

        if start_date:
            query = query.filter(Payment.payment_date >= start_date)

        if end_date:
            query = query.filter(Payment.payment_date <= end_date)

        if status:
            query = query.filter_by(status=status)

        result = query.scalar()
        return Decimal(result) if result else Decimal("0.00")

    def get_totals_by_currency(
        self,
        start_date: date,
        end_date: Optional[date] = None,
        group_by: Sequence[Any] = (),
        status: Optional[str] = None,
        user_id: Optional[int] = None,
        with_prepayments: bool = False,
    ) -> List[Any]:
        """
        Sums of the payments of a period: a row per currency for each value of the group_by columns.

        Args:
            user_id: Only payments for projects this user has time entries on
            with_prepayments: Also what was paid from a prepayment. That money came in earlier, so it is left out

        Returns:
            Rows with the group_by columns, currency_code, payment_count, amount, gateway_fee and net_amount
        """
        # As Payment.currency_code. A literal '': PostgreSQL would not match two bound ones in SELECT and GROUP BY
        currency = func.coalesce(func.nullif(Payment.currency, literal_column("''")), Invoice.currency_code)
        query = (
            db.session.query(
                *group_by,
                currency.label("currency_code"),
                func.count(Payment.id).label("payment_count"),
                func.sum(Payment.amount).label("amount"),
                func.sum(Payment.gateway_fee).label("gateway_fee"),
                func.sum(Payment.net_amount).label("net_amount"),
            )
            .select_from(Payment)
            .join(Invoice, Payment.invoice_id == Invoice.id)
            .filter(Payment.payment_date >= start_date)
        )

        if end_date:
            query = query.filter(Payment.payment_date <= end_date)

        if not with_prepayments:
            query = query.filter(Payment.client_money())

        if status:
            query = query.filter(Payment.status == status)

        if user_id:
            # Not a join: it would repeat a payment for each time entry of the user
            worked_on = db.session.query(TimeEntry.project_id).filter(TimeEntry.user_id == user_id)
            query = query.filter(Invoice.project_id.in_(worked_on))

        return query.group_by(*group_by, currency).all()

    def get_total_for_invoice(self, invoice_id: int) -> Decimal:
        """Get total payments for an invoice"""
        return self.get_total_amount(invoice_id=invoice_id, status="completed")

    def get_by_gateway_transaction(self, invoice_id: int, transaction_id: str) -> Optional[Payment]:
        """Get the payment of an invoice that records this transaction of a payment provider"""
        return self.model.query.filter_by(invoice_id=invoice_id, gateway_transaction_id=transaction_id).first()

    def get_with_invoices(self, payment_ids: List[int]) -> List[Payment]:
        """Get payments with their invoices, those of one invoice next to each other"""
        query = self.model.query.options(joinedload(Payment.invoice)).filter(Payment.id.in_(payment_ids))
        return query.order_by(Payment.invoice_id, Payment.id).all()

    def get_as_saved(self, invoice_id: int, payment_ids: List[int]) -> List[Payment]:
        """Get payments of an invoice as they are in the database now, even if this session has read them before"""
        query = self.model.query.filter(Payment.invoice_id == invoice_id, Payment.id.in_(payment_ids))
        return query.order_by(Payment.id).populate_existing().all()
