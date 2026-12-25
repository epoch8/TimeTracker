"""
Prepayments of clients: money received in advance, money returned, and what is left.

What is left never goes below zero: every change of the money first holds the row of the prepayment, then reads
what is left, then writes. Methods that change something do not commit, the caller does.
"""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Collection, Dict, List, NamedTuple, Optional, Set, Tuple

from flask_babel import gettext as _
from sqlalchemy.orm import joinedload

from app import db
from app.models import (
    BillingEntity,
    Client,
    ClientEntity,
    Invoice,
    Payment,
    Prepayment,
    PrepaymentReceipt,
    Project,
    TimeEntry,
    User,
)
from app.models.currency import EnteredRate, parse_rate
from app.models.prepayment import RECEIPT
from app.repositories.prepayment_repository import PrepaymentRepository
from app.services.currency_service import CurrencyService
from app.services.invoice_time_service import InvoiceTimeService
from app.services.payment_service import payment_amount_error
from app.utils.hour_rates import HoursValue, RateTable, round_money
from app.utils.invoice_currency import CENT, normalize_currency_code

ZERO = Decimal("0")
# PrepaymentReceipt.amount and original_amount are Numeric(12, 2)
MAX_AMOUNT = Decimal(10) ** 10
# A currency and a project, None for all projects: what a prepayment is for
Kind = Tuple[str, Optional[int]]
# Columns of money that came in the currency of the prepayment
NOT_CONVERTED = dict.fromkeys(("original_currency", "original_amount", "exchange_rate", "exchange_rate_text"))


class Target(NamedTuple):
    """What a new prepayment is for: a currency, and a project or all projects of the client."""

    currency: str
    project: Optional[Project]

    @property
    def kind(self) -> Kind:
        """The target as it is compared with the prepayments that the client has."""
        return self.currency, self.project.id if self.project else None

    @property
    def value(self) -> str:
        """The target in an address: ``USD`` or ``USD-12``."""
        return f"{self.currency}-{self.project.id}" if self.project else self.currency


class ReceiptData(NamedTuple):
    """What a person enters about money received or returned; the amounts and the rate as they are typed.

    Money in another currency than the prepayment's is recorded at a ``rate``: what one ``rate_base``, one of the
    two currencies, costs in the other one. The rate or the ``amount`` may be empty: it is calculated, and the
    refusal 'check_rate' returns the filled ``data`` to agree with. ``day_rate`` then names the rate of the day that
    was filled in, and for which day: the rate is looked up again when the day is corrected.
    """

    received_on: Optional[date]
    amount: str = ""
    original_amount: str = ""
    original_currency: str = ""
    rate: str = ""
    rate_base: str = ""
    client_entity_id: Optional[int] = None
    billing_entity_id: Optional[int] = None
    reference: str = ""
    note: str = ""
    day_rate: str = ""

    @classmethod
    def of(cls, receipt: PrepaymentReceipt) -> "ReceiptData":
        """Return the values of a saved receipt to correct them. Saved as they are, they change nothing."""
        rate = EnteredRate.from_text(receipt.exchange_rate_text) if receipt.exchange_rate_text else None
        return cls(
            received_on=receipt.received_on,
            amount=str(receipt.amount),
            original_amount=str(receipt.original_amount or ""),
            original_currency=receipt.original_currency or "",
            rate=f"{rate.number:f}" if rate else "",
            rate_base=rate.base if rate else "",
            client_entity_id=receipt.client_entity_id,
            billing_entity_id=receipt.billing_entity_id,
            reference=receipt.reference or "",
            note=receipt.note or "",
        )


class OurBalance(NamedTuple):
    """An estimate of what stays when the drafts are issued and the unbilled work is billed: not for the client.

    ``other_currencies``: hours by the currency of their rate, not converted. ``without_rate``: hours that have
    no rate. Neither is in ``amount``, which may be below zero.
    """

    amount: Decimal
    other_currencies: Dict[str, Decimal]
    without_rate: Decimal


class HistoryLine(NamedTuple):
    """Money that came to a prepayment or left it: a ``receipt``, otherwise the payment of an invoice.

    ``invoice`` is empty when it is not open to the person who looks.
    """

    day: date
    amount: Decimal
    receipt: Optional[PrepaymentReceipt] = None
    invoice: Optional[Invoice] = None


def money_text(amount: Decimal, currency: str) -> str:
    """Return an amount to show in a message: ``12,000.00 USD``."""
    return f"{amount:,.2f} {currency}"


def refused(error: str, message: str, field: Optional[str] = None) -> Dict[str, Any]:
    """Return the answer of a method that did not do what was asked; ``message`` is for the person."""
    return {"success": False, "error": error, "message": message, "field": field}


def _parse_amount(text: str) -> Tuple[Decimal, Optional[str]]:
    """Return an amount rounded to the cent, and why it cannot be recorded."""
    if not text.strip():
        return Decimal("0"), _("Enter the amount.")
    try:
        amount = Decimal(text.strip())
    except ArithmeticError:
        return Decimal("0"), _("Invalid payment amount")
    error = payment_amount_error(amount, MAX_AMOUNT)
    return Decimal("0") if error else round_money(amount), error


class PrepaymentService:
    """Service for prepayments of clients"""

    def __init__(self):
        self.prepayments = PrepaymentRepository()

    # Reading

    def balance(self, prepayment: Prepayment) -> Decimal:
        """Return what is left of the prepayment."""
        return self.prepayments.balances([prepayment.id])[prepayment.id]

    def returnable(self, prepayment: Prepayment, refund: Optional[PrepaymentReceipt] = None) -> Decimal:
        """Return how much can go back to the client: what is left, and what the corrected ``refund`` has taken."""
        return self.balance(prepayment) + (refund.amount if refund else 0)

    def our_balance(
        self,
        prepayment: Prepayment,
        left: Decimal,
        drafts: Decimal = ZERO,
        paid_elsewhere: Collection[int] = (),
    ) -> OurBalance:
        """Return what stays of ``left`` when the drafts are issued and the finished unbilled hours are billed.

        ``drafts``: what is to be paid from the prepayment for them, as it is on the drafts. The hours are without
        tax, and those of the projects in ``paid_elsewhere`` are left out: another prepayment pays for them.
        """
        projects = db.session.query(Project.id).filter_by(client_id=prepayment.client_id, billable=True)
        if prepayment.project_id:
            query = InvoiceTimeService.unbilled_query([row.id for row in projects.filter_by(id=prepayment.project_id)])
        else:
            query = InvoiceTimeService.unbilled_query([row.id for row in projects], client_id=prepayment.client_id)
        if paid_elsewhere:
            query = query.filter(db.or_(TimeEntry.project_id.is_(None), TimeEntry.project_id.notin_(paid_elsewhere)))
        entries = query.options(
            joinedload(TimeEntry.project).joinedload(Project.client_obj), joinedload(TimeEntry.client)
        ).all()

        rates = RateTable(entry.project_id for entry in entries)
        by_currency: Dict[str, HoursValue] = defaultdict(HoursValue)
        without_rate = HoursValue()
        for entry in entries:
            rate = rates(entry)
            value = by_currency[rate.currency or prepayment.currency_code] if rate.found else without_rate
            value.add(entry, rates)
        worked = by_currency.pop(prepayment.currency_code, HoursValue())
        return OurBalance(
            round_money(left - drafts - worked.amount),
            {currency: value.hours for currency, value in sorted(by_currency.items())},
            without_rate.hours,
        )

    def targets(self, client: Client, user: User) -> List[Target]:
        """Return what a new prepayment of the client can be for; nothing when the client is archived.

        The currency is one that the client is billed in, otherwise the money could not pay its invoices. Money
        that comes in another currency is recorded with a rate.
        """
        if client.status != "active":
            return []
        allowed = user.get_allowed_project_ids()
        projects = [
            project
            for project in client.projects.filter(Project.status != "archived").order_by(Project.name)
            if project.effective_currency and (allowed is None or project.id in allowed)
        ]
        # Without a currency of the client itself, a prepayment is for one of the projects
        currencies = {client.currency_code, *(p.effective_currency for p in projects)} if client.currency_code else ()
        return [Target(currency, None) for currency in sorted(currencies)] + [
            Target(project.effective_currency, project) for project in projects
        ]

    @staticmethod
    def _paid_elsewhere(prepayment: Prepayment, existing: Set[Kind], with_money: Set[Kind]) -> Set[int]:
        """Projects whose work is taken off another prepayment in this currency, so that it is taken off once.

        As when an invoice is made, the one for its project comes first while it has money. Then it is the one for all
        projects, if the client has it, also without money.
        """
        currency, project_id = prepayment.currency_code, prepayment.project_id
        if project_id is None:
            return {other for code, other in with_money if code == currency and other}
        used_up = (currency, project_id) not in with_money
        return {project_id} if used_up and (currency, None) in existing else set()

    def visible(self, client: Client, user: User) -> List[Prepayment]:
        """Return the prepayments of the client that the user may see: not those for a project hidden from them."""
        return self._open_to(self.prepayments.of_client(client.id), user.get_allowed_project_ids())

    @staticmethod
    def _open_to(prepayments: List[Prepayment], allowed: Optional[List[int]]) -> List[Prepayment]:
        """Leave out the prepayments for projects that are not ``allowed``; None allows all of them."""
        return [
            prepayment
            for prepayment in prepayments
            if allowed is None or prepayment.project_id is None or prepayment.project_id in allowed
        ]

    def overview(self, client: Client, user: User) -> Dict[str, Any]:
        """Return what the page of the client shows: the prepayments with their money, and new ones to choose."""
        allowed = user.get_allowed_project_ids()
        rows = self.prepayments.of_client(client.id)
        prepayments = self._open_to(rows, allowed)
        left = self.prepayments.balances(prepayment.id for prepayment in rows)
        with_money = self._with_money(rows, left)
        ids = [prepayment.id for prepayment in prepayments]
        payments, drafts = defaultdict(list), self.prepayments.owed_on_drafts(ids)
        for payment in self.prepayments.paid_invoices(ids):
            payments[payment.prepayment_id].append(payment)
        # The estimate counts hours of all projects, so it is for those who may see all of them
        whole = allowed is None or {project.id for project in client.projects} <= set(allowed)
        taken = {(prepayment.currency_code, prepayment.project_id) for prepayment in prepayments}

        def can_get_money(kind: Kind) -> bool:
            return self._no_money_error(client, *kind, with_money) is None

        new = [target for target in self.targets(client, user) if target.kind not in taken]
        offered = [target for target in new if can_get_money(target.kind)]
        return {
            "prepayments": [
                {
                    "prepayment": prepayment,
                    "history": self._history(prepayment, payments[prepayment.id], user),
                    "received": sum(r.amount for r in prepayment.receipts if not r.is_refund),
                    "returned": sum(r.amount for r in prepayment.receipts if r.is_refund),
                    "paid": sum(payment.amount for payment in payments[prepayment.id]),
                    "left": left[prepayment.id],
                    "ours": (
                        self.our_balance(
                            prepayment,
                            left[prepayment.id],
                            drafts.get(prepayment.id, ZERO),
                            self._paid_elsewhere(prepayment, taken, with_money),
                        )
                        if whole
                        else None
                    ),
                    "can_add": can_get_money((prepayment.currency_code, prepayment.project_id)),
                }
                for prepayment in prepayments
            ],
            "targets": offered,
            "blocked": bool(new) and not offered,  # by what the client has already
        }

    @staticmethod
    def _history(prepayment: Prepayment, payments: List[Payment], user: User) -> List[HistoryLine]:
        """Return where the money came from and where it went, the latest first."""
        from app.services.invoice_service import InvoiceService

        can_open = InvoiceService().user_can_access_invoice
        lines = [
            HistoryLine(
                p.payment_date, p.amount, invoice=p.invoice if can_open(p.invoice, user.id, user.is_admin) else None
            )
            for p in payments
        ]
        lines += [HistoryLine(r.received_on, r.amount, receipt=r) for r in prepayment.receipts]
        return sorted(lines, key=lambda line: line.day, reverse=True)

    # What a prepayment does not allow elsewhere. It holds with the module switched off too: the money is there

    def has_prepayment(self, client_id: Optional[int] = None, project_id: Optional[int] = None) -> bool:
        """Return whether money was prepaid for the client or for the project, so that it cannot be deleted."""
        owner = {"client_id": client_id} if client_id else {"project_id": project_id}
        return self.prepayments.exists(**owner)

    def project_move_error(self, project: Project, changes: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Return why the project cannot get another ``client_id``, or None: its prepayment is of this client."""
        if changes.get("client_id", project.client_id) == project.client_id or not self.has_prepayment(
            project_id=project.id
        ):
            return None
        return refused(
            "project_has_prepayment",
            _("A client has prepaid money for this project, so it cannot be moved to another client."),
        )

    def prepaid_hours_error(self, client: Client, hours: Optional[Decimal]) -> Optional[str]:
        """Return why the client cannot get prepaid hours every month, or None."""
        if not hours or client.prepaid_plan_enabled:
            return None
        balances = self.prepayments.balances(row.id for row in self.prepayments.of_client(client.id))
        if not any(balances.values()):
            return None
        return _("This client has a prepayment with money left. Use either prepaid hours or a prepayment.")

    # Writing

    def create(self, client: Client, target: Target, data: ReceiptData, user_id: Optional[int]) -> Dict[str, Any]:
        """
        Create a prepayment with the first money received for it. ``target`` is one of ``targets``.

        Returns:
            dict with 'success' and 'message', and 'prepayment' or 'error' and 'field'
        """
        values = self._receipt_values(data, target.currency, client.id)
        if "error" in values:
            return values
        self.prepayments.hold(client)  # its prepayments are created one after another
        project_id = target.project.id if target.project else None
        if any(row.project_id == project_id for row in self.prepayments.of_client(client.id, target.currency)):
            return refused("exists", _("The client has this prepayment already. Add the money to it."))
        error = self._no_money_error(client, target.currency, project_id)
        if error:
            return error
        prepayment = Prepayment(
            client_id=client.id,
            project_id=project_id,
            currency_code=target.currency,
            created_by=user_id,
        )
        prepayment.receipts.append(PrepaymentReceipt(kind=RECEIPT, created_by=user_id, **values))
        db.session.add(prepayment)
        db.session.flush()
        return {"success": True, "message": self._saved_message(prepayment.receipts[0]), "prepayment": prepayment}

    def add(
        self, prepayment: Prepayment, kind: str, data: ReceiptData, user_id: Optional[int], confirmed: bool = False
    ) -> Dict[str, Any]:
        """
        Record more money received (``receipt``) or money returned to the client (``refund``).

        The same money recorded twice is refused with the error 'duplicate' until it is ``confirmed``.

        Returns:
            dict with 'success' and 'message', and 'error' and 'field' when nothing is recorded
        """
        values = self._receipt_values(data, prepayment.currency_code, prepayment.client_id)
        if "error" in values:
            return values
        if not self.prepayments.hold(prepayment):
            return self._gone()
        if kind == RECEIPT:
            error = self._no_money_error(prepayment.client, prepayment.currency_code, prepayment.project_id)
            if error:
                return error
        key = values["received_on"], values["amount"], values["reference"]
        if not confirmed and self.prepayments.has_receipt(prepayment.id, kind, *key):
            return refused("duplicate", _("The same amount is already recorded for this day. Is this another one?"))
        receipt = PrepaymentReceipt(prepayment_id=prepayment.id, kind=kind, created_by=user_id, **values)
        error = self._below_zero(prepayment, receipt.signed_amount)
        if error:
            return error
        db.session.add(receipt)
        db.session.flush()
        db.session.expire(prepayment, ["receipts"])
        return {"success": True, "message": self._saved_message(receipt)}

    def edit(self, prepayment: Prepayment, receipt_id: int, data: ReceiptData) -> Dict[str, Any]:
        """Correct a receipt or a refund. The result is as in ``add``."""
        values = self._receipt_values(data, prepayment.currency_code, prepayment.client_id)
        if "error" in values:
            return values
        receipt = self._hold_receipt(prepayment, receipt_id)
        if receipt is None:
            return self._gone()
        error = self._below_zero(prepayment, (values["amount"] - receipt.amount) * (-1 if receipt.is_refund else 1))
        if error:
            return error
        for name, value in values.items():
            setattr(receipt, name, value)
        db.session.flush()
        return {"success": True, "message": _("The record is saved: %(amount)s", amount=self._amount_text(receipt))}

    def delete(self, prepayment: Prepayment, receipt_id: int) -> Dict[str, Any]:
        """Delete a receipt entered by mistake, and the prepayment with the last one. The result is as in ``add``."""
        receipt = self._hold_receipt(prepayment, receipt_id)
        if receipt is None:
            return self._gone()
        error = self._below_zero(prepayment, -receipt.signed_amount)
        if error:
            return error
        db.session.delete(receipt)
        db.session.flush()
        db.session.expire(prepayment, ["receipts"])
        if self.prepayments.is_unused(prepayment.id):
            self.prepayments.forget_choice(prepayment.id)
            db.session.delete(prepayment)
            db.session.flush()
        return {"success": True, "message": _("The record is deleted.")}

    def _hold_receipt(self, prepayment: Prepayment, receipt_id: int) -> Optional[PrepaymentReceipt]:
        """Hold the prepayment and read the receipt again: somebody may have changed or deleted it meanwhile."""
        return self.prepayments.get_receipt(prepayment.id, receipt_id) if self.prepayments.hold(prepayment) else None

    @staticmethod
    def _gone() -> Dict[str, Any]:
        return refused("not_found", _("Somebody has just deleted this record."))

    def _below_zero(self, prepayment: Prepayment, change: Decimal) -> Optional[Dict[str, Any]]:
        """Refuse a change that takes more than is left. Call it while the prepayment is held."""
        left = self.balance(prepayment)
        if left + change >= 0:
            return None
        message = _(
            "Only %(left)s is left in this prepayment, it cannot go below zero.",
            left=money_text(left, prepayment.currency_code),
        )
        return refused("below_zero", message, "amount")

    @staticmethod
    def _with_money(prepayments: List[Prepayment], left: Dict[int, Decimal]) -> Set[Kind]:
        """Return what the prepayments that have money left are for."""
        return {(row.currency_code, row.project_id) for row in prepayments if left[row.id]}

    def _no_money_error(
        self, client: Client, currency: str, project_id: Optional[int], with_money: Optional[Set[Kind]] = None
    ) -> Optional[Dict[str, Any]]:
        """Why this prepayment, a new one or one with nothing left, cannot get money next to what the client has.

        ``with_money``: from ``_with_money`` when it is known already, otherwise it is read now. The message names
        no other project and no amount: the person may not be allowed to see them.
        """
        if client.prepaid_plan_enabled:
            message = _("This client has prepaid hours every month. Set them to 0 to record a prepayment.")
            return refused("prepaid_hours", message)
        # Next to one for all projects it would not be clear from which of them an invoice is to be paid
        if with_money is None:
            rows = self.prepayments.of_client(client.id, currency)
            with_money = self._with_money(rows, self.prepayments.balances(row.id for row in rows))
        others = {other for code, other in with_money if code == currency and other != project_id}
        if not others or None not in (project_id, *others):
            return None
        message = _(
            "This client has another prepayment in %(currency)s with money left. Use it up or return it first. If it "
            "is not on the page of the client, it is for a project that you cannot open.",
            currency=currency,
        )
        return refused("other_kind", message)

    # From the typed values to the columns

    def _receipt_values(self, data: ReceiptData, currency: str, client_id: int) -> Dict[str, Any]:
        """Return the columns of a receipt, or a refusal. It may ask the bank for a rate, so call it before a lock."""
        if not data.received_on or data.received_on > CurrencyService.today():
            return refused("invalid", _("Enter a date that is not in the future."), "received_on")
        payer = db.session.get(ClientEntity, data.client_entity_id) if data.client_entity_id else None
        if data.client_entity_id and (payer is None or payer.client_id != client_id):
            return refused("invalid", _("Selected legal entity not found"))
        if data.billing_entity_id and db.session.get(BillingEntity, data.billing_entity_id) is None:
            return refused("invalid", _("Selected legal entity not found"))
        money = self._money(data, currency)
        if "error" in money:
            return money
        return {
            **money,
            "received_on": data.received_on,
            "client_entity_id": data.client_entity_id,
            "billing_entity_id": data.billing_entity_id,
            "reference": data.reference.strip()[:100] or None,
            "note": data.note.strip() or None,
        }

    def _money(self, data: ReceiptData, currency: str) -> Dict[str, Any]:
        """Return the amount in the currency of the prepayment and, for another currency, the original and the rate."""
        if not (data.original_amount or data.original_currency or data.rate):
            amount, error = _parse_amount(data.amount)
            return refused("invalid", error, "amount") if error else {"amount": amount, **NOT_CONVERTED}

        source = normalize_currency_code(data.original_currency)
        if not source or source == currency:
            return refused("invalid", _("Choose the currency in which the money came."), "original_currency")
        original, error = _parse_amount(data.original_amount)
        if error:
            return refused("invalid", error, "original_amount")
        data = self._without_outdated_rate(data)
        convert = self._by_rate if data.rate else self._rate_to_check
        return convert(data, original, source, currency)

    @staticmethod
    def _without_outdated_rate(data: ReceiptData) -> ReceiptData:
        """Empty the rate that was filled in for another day or currency. One that a person has corrected stays."""
        filled = data.day_rate.split()
        if len(filled) != 4 or data.rate != filled[2] or filled[:2] == [str(data.received_on), data.original_currency]:
            return data
        return data._replace(rate="", amount="" if data.amount == filled[3] else data.amount, day_rate="")

    def _by_rate(self, data: ReceiptData, original: Decimal, source: str, currency: str) -> Dict[str, Any]:
        """Convert at the typed rate. The amount has to agree with it; an empty one is calculated to be checked."""
        number = parse_rate(data.rate)
        if number is None:
            return refused("invalid", _("Enter a number greater than 0 and below 10,000,000,000."), "rate")
        if data.rate_base not in (currency, source):
            return refused(
                "invalid", _("Choose for which currency the rate is: one unit of it costs so much."), "rate_base"
            )
        rate = EnteredRate(data.rate_base, number, source if data.rate_base == currency else currency)
        converted = round_money(rate.convert(original, source))
        amount, error = _parse_amount(data.amount or str(converted))
        if error:
            return refused("invalid", error, "amount")
        exchange_rate = parse_rate(rate.convert(Decimal(1), source))
        if exchange_rate is None:
            return refused("invalid", _("Check the amounts and the rate: they do not fit together."), "rate")
        if not data.amount:
            return self._to_check(data, original, source, currency, rate, amount)
        # To the cent; of millions, to the eight digits that a rate has after the point
        if abs(converted - amount) > CENT + amount / 10**8:
            message = _(
                "At this rate it is %(amount)s. Correct the rate or the amount, or leave the amount empty.",
                amount=money_text(converted, currency),
            )
            return refused("invalid", message, "amount")
        return {
            "amount": amount,
            "original_currency": source,
            "original_amount": original,
            "exchange_rate": exchange_rate,
            "exchange_rate_text": rate.text,
        }

    def _rate_to_check(self, data: ReceiptData, original: Decimal, source: str, currency: str) -> Dict[str, Any]:
        """No rate is typed: offer the one of both amounts, or of the day, which a person has to agree with."""
        day = None
        if data.amount:
            amount, error = _parse_amount(data.amount)
            if error:
                return refused("invalid", error, "amount")
            multiplier = amount / original
        else:
            found = CurrencyService.find_rate(source, currency, data.received_on)
            if found is None:
                message = _("No rate of this day is known. Enter it, or the amount in %(currency)s.", currency=currency)
                return {**refused("invalid", message, "rate"), "data": data}
            amount, multiplier, day = None, found.rate, found.published_on or data.received_on
        rate = EnteredRate.usual(source, multiplier, currency)
        number = parse_rate(rate.number)
        if number is None:
            return refused("invalid", _("Check the amounts and the rate: they do not fit together."), "rate")
        rate = rate._replace(number=number)
        amount = amount or round_money(rate.convert(original, source))
        return self._to_check(data, original, source, currency, rate, amount, day)

    @staticmethod
    def _to_check(
        data: ReceiptData,
        original: Decimal,
        source: str,
        currency: str,
        rate: EnteredRate,
        amount: Decimal,
        day: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Fill in what was calculated and ask to check it: nothing is saved that nobody has seen."""
        values = {"rate": rate.text, "original": money_text(original, source), "amount": money_text(amount, currency)}
        filled = data._replace(amount=str(amount), rate=f"{rate.number.normalize():f}", rate_base=rate.base)
        if day:
            message = _(
                "Check and save: the rate of %(day)s is %(rate)s, so %(original)s is %(amount)s.",
                day=day.isoformat(),
                **values,
            )
            filled = filled._replace(
                day_rate=f"{data.received_on} {data.original_currency} {filled.rate} {filled.amount}"
            )
        else:
            message = _("Check and save: at %(rate)s, %(original)s is %(amount)s.", **values)
        return {**refused("check_rate", message, "rate"), "data": filled}

    @staticmethod
    def _amount_text(receipt: PrepaymentReceipt) -> str:
        """Return the amount of a record for a message, with the original money when it came in another currency."""
        amount = money_text(receipt.amount, receipt.prepayment.currency_code)
        if not receipt.original_currency:
            return amount
        return _(
            "%(amount)s (%(original)s at %(rate)s)",
            amount=amount,
            original=money_text(receipt.original_amount, receipt.original_currency),
            rate=receipt.exchange_rate_text,
        )

    def _saved_message(self, receipt: PrepaymentReceipt) -> str:
        """Return what to say about money just recorded."""
        amount = self._amount_text(receipt)
        if receipt.is_refund:
            return _("Money returned to the client: %(amount)s", amount=amount)
        return _("Money received: %(amount)s", amount=amount)
