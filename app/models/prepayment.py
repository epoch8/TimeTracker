"""Money that a client pays in advance, before there are invoices.

Part of the optional "Prepayments" module (``prepayments``). With the module off the records stay as they are.
"""

from datetime import datetime
from decimal import Decimal

from app import db

RECEIPT = "receipt"  # the client paid
REFUND = "refund"  # money that was not used went back to the client


class Prepayment(db.Model):
    """Prepaid money of a client in one currency, for all of the client's projects or for one of them.

    What is left is not a column, so that it cannot differ from the records it follows from: received, less
    returned, less paid for invoices (``PrepaymentRepository.balances``).
    """

    __tablename__ = "prepayments"

    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(
        db.Integer, db.ForeignKey("clients.id", name="fk_prepayments_client_id"), nullable=False, index=True
    )
    # Empty: for all projects of the client
    project_id = db.Column(
        db.Integer, db.ForeignKey("projects.id", name="fk_prepayments_project_id"), nullable=True, index=True
    )
    currency_code = db.Column(db.String(3), nullable=False)
    created_by = db.Column(
        db.Integer, db.ForeignKey("users.id", name="fk_prepayments_created_by", ondelete="SET NULL"), nullable=True
    )
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    client = db.relationship("Client")
    project = db.relationship("Project")
    receipts = db.relationship(
        "PrepaymentReceipt",
        back_populates="prepayment",
        order_by="desc(PrepaymentReceipt.received_on), desc(PrepaymentReceipt.id)",
    )

    def __repr__(self) -> str:
        return f"<Prepayment {self.id} of client {self.client_id} in {self.currency_code}>"


class PrepaymentReceipt(db.Model):
    """Money received for a prepayment, or returned from it to the client.

    ``amount`` is in the currency of the prepayment. When the money came in another currency, the four columns
    from ``original_currency`` on say how much it was and at which rate it is counted.
    """

    __tablename__ = "prepayment_receipts"

    id = db.Column(db.Integer, primary_key=True)
    prepayment_id = db.Column(
        db.Integer,
        db.ForeignKey("prepayments.id", name="fk_prepayment_receipts_prepayment_id"),
        nullable=False,
        index=True,
    )
    kind = db.Column(db.String(10), nullable=False, default=RECEIPT)
    received_on = db.Column(db.Date, nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    original_currency = db.Column(db.String(3), nullable=True)
    original_amount = db.Column(db.Numeric(12, 2), nullable=True)
    exchange_rate = db.Column(db.Numeric(18, 8), nullable=True)  # what one unit of the original currency is worth
    exchange_rate_text = db.Column(db.String(64), nullable=True)  # as people write it: 1 USD = 2.5857 GEL
    # Who paid and who of us received it, from the optional modules of legal entities
    client_entity_id = db.Column(
        db.Integer, db.ForeignKey("client_entities.id", name="fk_prepayment_receipts_client_entity_id"), nullable=True
    )
    billing_entity_id = db.Column(
        db.Integer, db.ForeignKey("billing_entities.id", name="fk_prepayment_receipts_billing_entity_id"), nullable=True
    )
    reference = db.Column(db.String(100), nullable=True)
    note = db.Column(db.Text, nullable=True)  # internal
    created_by = db.Column(
        db.Integer,
        db.ForeignKey("users.id", name="fk_prepayment_receipts_created_by", ondelete="SET NULL"),
        nullable=True,
    )
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        db.CheckConstraint("kind IN ('receipt', 'refund')", name="ck_prepayment_receipts_kind"),
        db.CheckConstraint("amount > 0", name="ck_prepayment_receipts_amount"),
        db.CheckConstraint(
            "(original_currency IS NULL AND original_amount IS NULL AND exchange_rate IS NULL"
            " AND exchange_rate_text IS NULL) OR (original_currency IS NOT NULL AND original_amount IS NOT NULL"
            " AND exchange_rate IS NOT NULL AND exchange_rate_text IS NOT NULL)",
            name="ck_prepayment_receipts_original",
        ),
    )

    prepayment = db.relationship("Prepayment", back_populates="receipts")
    client_entity = db.relationship("ClientEntity")
    billing_entity = db.relationship("BillingEntity")

    def __repr__(self) -> str:
        return f"<PrepaymentReceipt {self.id}: {self.kind} {self.amount}, prepayment {self.prepayment_id}>"

    @property
    def is_refund(self) -> bool:
        """True for money returned to the client."""
        return self.kind == REFUND

    @property
    def signed_amount(self) -> Decimal:
        """What the record adds to the prepayment: below zero for money returned."""
        return -self.amount if self.is_refund else self.amount
