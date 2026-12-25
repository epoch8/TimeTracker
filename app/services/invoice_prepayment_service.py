"""
Paying invoices from a prepayment of the client.

A draft names the prepayment that it is to be paid from in ``Invoice.prepayment_id``. The money is taken when the
invoice is issued and goes back when it is cancelled, both in ``InvoiceService.transition_status``. What was taken
is a ``Payment`` with a ``prepayment_id``; given back, it stays in the history as refunded.

The order of locks is the invoice, the counter of its number, the prepayment. Methods that change something do not
commit, the caller does.
"""

from datetime import date
from decimal import Decimal
from typing import Any, Dict, NamedTuple, Optional, Tuple

from flask_babel import gettext as _

from app import db
from app.models import Invoice, Payment, Prepayment, Settings, User
from app.models.prepayment import RECEIPT
from app.repositories import InvoiceRepository
from app.repositories.prepayment_repository import PrepaymentRepository
from app.services.currency_service import CurrencyService
from app.services.payment_service import PaymentService, lock_invoice, payment_currency
from app.services.prepayment_service import PrepaymentService, ReceiptData, Target, money_text, refused
from app.utils.billing_entities import module_on_by_settings
from app.utils.hour_rates import round_money
from app.utils.scope_filter import user_can_access_client, user_can_access_project

ZERO = Decimal("0")
# Why ``InvoiceService.transition_status`` refuses a change; the message is for the person
PREPAYMENT_STATUS_ERRORS = ("prepayment_not_applicable", "later_prepayment_draws")
# Changes of a draft that add something else than work, which a prepayment is not for unless a person says so
ADDS_COSTS = ("add_good", "add_project_goods", "log_expense", "log_cost", "log_missing_cost")


class DraftPrepayment(NamedTuple):
    """What the pages of a draft say about the prepayment. The amounts are None for who may not see them.

    ``chosen``: the draft is to be paid from it. ``refusal``: why that is not possible any more.
    ``other_currency``: the invoice has to be in the ``currency`` of the prepayment to be paid from it.
    ``other_work``: the prepayment is for one project and the invoice bills more, as ``refusal`` says. Both are only
    hints, there is nothing to choose.
    """

    currency: str
    chosen: bool = False
    refusal: Optional[str] = None
    other_currency: bool = False
    other_work: bool = False
    left: Optional[Decimal] = None
    amount: Optional[Decimal] = None
    due: Optional[Decimal] = None

    @property
    def on_issue(self) -> str:
        """What to say before the invoice is issued or sent; empty when nothing will be taken."""
        if not self.chosen or self.refusal:
            return ""
        if self.amount is None:
            return _("The invoice will be paid from the prepayment.")
        if not self.amount:
            return ""
        return _("%(amount)s will be paid from the prepayment.", amount=money_text(self.amount, self.currency))


class IssuedPrepayment(NamedTuple):
    """What the page of an issued invoice says about the prepayment. The amounts are None for who may not see them.

    ``paid``: the invoice is paid from it, ``amount`` of it; ``left``: what was left then, unless more was taken
    or given back later. ``available``: the invoice can be paid from it now, and this is left in it.
    """

    currency: str
    paid: bool = False
    amount: Optional[Decimal] = None
    left: Optional[Decimal] = None
    available: Optional[Decimal] = None


def _may_see_money(user: User, invoice: Invoice, prepayment: Optional[Prepayment]) -> bool:
    """Whether the person may see and move the money of the prepayment."""
    if not user.is_admin and not user.has_permission("manage_payments"):
        return False
    if not user_can_access_client(user, invoice.client_id):
        return False
    project_id = prepayment.project_id if prepayment else None
    return not project_id or user_can_access_project(user, project_id)


def _may_choose(user: Optional[User], invoice: Invoice, prepayment: Prepayment) -> bool:
    """Whether the person may have the invoice paid from it: the client, or the project of the invoice, is open."""
    if prepayment.project_id:
        return user_can_access_project(user, prepayment.project_id)
    if user_can_access_client(user, invoice.client_id):
        return True
    project = invoice.project
    return bool(project) and project.client_id == invoice.client_id and user_can_access_project(user, project.id)


class InvoicePrepaymentService:
    """Service that pays invoices from prepayments and gives the money back"""

    def __init__(self):
        self.prepayments = PrepaymentRepository()
        self.invoices = InvoiceRepository()
        self._module_on: Optional[bool] = None

    @property
    def module_on(self) -> bool:
        """Whether the module is on for the installation. Who is signed in does not matter: jobs issue invoices too."""
        # Not a cached_property: before Python 3.12 all threads share its lock, and the query may wait for a held row
        if self._module_on is None:
            self._module_on = module_on_by_settings("prepayments", Settings.query.first())
        return self._module_on

    # Which prepayment

    def refusal(self, prepayment: Prepayment, invoice: Invoice) -> Optional[str]:
        """Return why the invoice cannot be paid from the prepayment, or None."""
        if prepayment.client_id != invoice.client_id:
            return _("The prepayment is of another client.")
        currency = payment_currency(None, invoice)
        if prepayment.currency_code != currency:
            return _(
                "The invoice is in %(invoice)s and the prepayment is in %(prepayment)s.",
                invoice=currency,
                prepayment=prepayment.currency_code,
            )
        if prepayment.project_id and self.invoices.billed_project_ids(invoice) != {prepayment.project_id}:
            return _("The prepayment is for one project, and the invoice bills other work too.")
        return None

    def find_for(self, invoice: Invoice, only: Optional[int] = None, or_empty: bool = False) -> Optional[Prepayment]:
        """Return the prepayment with money left that fits the invoice, the one for its project first.

        ``only``: no other prepayment than this one. ``or_empty``: when none has money left, one without, to add to.
        """
        fitting = [
            prepayment
            for prepayment in self.prepayments.of_client(invoice.client_id, payment_currency(None, invoice))
            if only in (None, prepayment.id) and not self.refusal(prepayment, invoice)
        ]
        left = self.prepayments.balances(prepayment.id for prepayment in fitting) if fitting else {}
        with_money = [prepayment for prepayment in fitting if left[prepayment.id] > 0]
        found = with_money or (fitting if or_empty else [])
        return min(found, key=lambda prepayment: prepayment.project_id is None, default=None)

    def chosen(self, invoice: Invoice) -> Optional[Prepayment]:
        """Return the prepayment that the draft is to be paid from; None with the module switched off."""
        if not invoice.prepayment_id or not self.module_on:
            return None
        return db.session.get(Prepayment, invoice.prepayment_id)

    # A draft

    def choose_for_new_draft(self, invoice: Invoice) -> None:
        """Choose the prepayment that fits a draft just made, or just put into another currency.

        Only one that whoever made the draft may choose. With expenses, costs or goods a person decides.
        """
        if not self.module_on:
            return
        db.session.flush()
        prepayment = self._to_choose(invoice, db.session.get(User, invoice.created_by))
        if prepayment and not self.invoices.has_costs(invoice):
            invoice.prepayment_id = prepayment.id

    def _to_choose(self, invoice: Invoice, user: Optional[User]) -> Optional[Prepayment]:
        prepayment = self.find_for(invoice) if self.module_on else None
        return prepayment if prepayment and _may_choose(user, invoice, prepayment) else None

    def choose(self, invoice: Invoice, use: bool, user: User) -> Dict[str, Any]:
        """Decide whether the draft is to be paid from the prepayment that fits it."""
        lock_invoice(invoice)
        if invoice.status != "draft":
            return refused("invalid_status", _("The invoice is already issued."))
        prepayment = self._to_choose(invoice, user) if use else None
        if use and prepayment is None:
            return self._nothing_to_pay_from()
        invoice.prepayment_id = prepayment.id if prepayment else None
        if prepayment:
            return {"success": True, "message": _("The invoice will be paid from the prepayment when it is issued.")}
        return {"success": True, "message": _("The invoice will not be paid from the prepayment.")}

    def recheck_draft(
        self, invoice: Invoice, costs_changed: bool = False, currency_changed: bool = False
    ) -> Optional[str]:
        """The draft was changed: stop paying it from a prepayment that does not fit. Return what to tell, or None.

        A prepayment is for work: with expenses, costs or goods added, a person has to choose it again. In another
        currency the draft is to be paid from the one that fits now, the same as a new draft.
        """
        prepayment, reason = self.chosen(invoice), None
        if prepayment:
            db.session.flush()
            reason = self.refusal(prepayment, invoice)
            if costs_changed and not reason and self.invoices.has_costs(invoice):
                reason = _("A prepayment is for work, and the invoice has expenses, costs or goods.")
        if reason:
            invoice.prepayment_id = None
        if currency_changed and not invoice.prepayment_id:
            self.choose_for_new_draft(invoice)
        if not reason or invoice.prepayment_id:
            return None
        return _("%(reason)s It will not be paid from the prepayment.", reason=reason)

    def draft_info(self, invoice: Invoice, user: User) -> Optional[DraftPrepayment]:
        """Return what the pages of the draft say about the prepayment, or None. Only issuing takes the money."""
        if invoice.status != "draft" or not invoice.client or not self.module_on:
            return None
        chosen = self.chosen(invoice)
        prepayment = chosen or self._to_choose(invoice, user)
        if prepayment is None:
            return self._hint(invoice, user)
        info = DraftPrepayment(
            prepayment.currency_code, chosen=bool(chosen), refusal=chosen and self.refusal(chosen, invoice)
        )
        if not _may_see_money(user, invoice, prepayment):
            return info
        left, due = PrepaymentService().balance(prepayment), max(ZERO, invoice.outstanding_amount)
        amount = min(left, due)
        return info._replace(left=left, amount=amount, due=due - amount)

    def _hint(self, invoice: Invoice, user: User) -> Optional[DraftPrepayment]:
        """The client has prepaid money, but the invoice is in another currency or bills other projects too."""
        others = [
            prepayment
            for prepayment in self.prepayments.of_client(invoice.client_id)
            if _may_choose(user, invoice, prepayment)
        ]
        left = self.prepayments.balances(prepayment.id for prepayment in others) if others else {}
        currency, for_a_project = payment_currency(None, invoice), []
        for prepayment in others:
            if left[prepayment.id] <= 0:
                continue
            if prepayment.currency_code == currency:
                for_a_project.append(prepayment)
            elif prepayment.project_id in (None, invoice.project_id):
                shown = left[prepayment.id] if _may_see_money(user, invoice, prepayment) else None
                return DraftPrepayment(prepayment.currency_code, other_currency=True, left=shown)
        billed = self.invoices.billed_project_ids(invoice) if for_a_project else set()
        for prepayment in for_a_project:
            if prepayment.project_id in billed:
                return DraftPrepayment(currency, refusal=self.refusal(prepayment, invoice), other_work=True)
        return None

    # A change of the status. The invoice is held by the caller

    def status_error(self, invoice: Invoice, new_status: str, actor_id: Optional[int]) -> Optional[Dict[str, Any]]:
        """Return why the status cannot change because of the prepayment, or None: nothing has been changed yet."""
        if new_status == "cancelled":
            return self._later_draw_error(invoice, actor_id)
        prepayment = self.chosen(invoice)
        if prepayment is None:
            return None
        if actor_id and not _may_choose(db.session.get(User, actor_id), invoice, prepayment):
            message = _(
                "You have no access to this prepayment. Do not use it, or ask somebody with access to issue the invoice."
            )
            return refused("prepayment_not_applicable", message)
        reason = self.refusal(prepayment, invoice)
        if not reason:
            return None
        message = _("%(reason)s Correct the invoice, or do not pay it from the prepayment.", reason=reason)
        return refused("prepayment_not_applicable", message)

    def draw(self, invoice: Invoice, actor_id: Optional[int]) -> Decimal:
        """Pay the invoice from the chosen prepayment: what is owed, or what is left. Return how much was taken.

        No new money came in, so nobody gets a receipt and there is no event about a payment.
        """
        prepayment = self.chosen(invoice)
        if prepayment is None or invoice.is_settled or not self.prepayments.hold(prepayment):
            return ZERO
        left = PrepaymentService().balance(prepayment)
        amount = min(left, max(ZERO, invoice.outstanding_amount))
        if amount <= 0:
            return ZERO
        rows = PaymentService().payment_rows(invoice)
        self._add_payment(invoice, prepayment.id, amount, CurrencyService.today(), actor_id)
        PaymentService().apply_payment_change(invoice, rows, actor_id, rollback_on_number_error=False)
        if invoice.prepayment_drawn is None:  # money taken later does not change what the client's PDF says
            invoice.prepayment_drawn = amount
            invoice.prepayment_amount_due = max(ZERO, invoice.outstanding_amount)
            invoice.prepayment_balance_after = left - amount
        return amount

    def release(self, invoice: Invoice, actor_id: Optional[int]) -> Decimal:
        """Give everything that was taken for the invoice back to the prepayment. Return how much it was."""
        return self._give_back(invoice, invoice.prepaid_amount, actor_id)

    def return_surplus(self, invoice: Invoice, actor_id: Optional[int]) -> Decimal:
        """A credit note was issued: give back what is now paid too much, up to what was taken. Return how much."""
        return self._give_back(invoice, min(-invoice.outstanding_amount, invoice.prepaid_amount), actor_id)

    # An issued invoice

    def payable_from(self, invoice: Invoice) -> Optional[Prepayment]:
        """Return the prepayment that an issued invoice can be paid from now, or None.

        One invoice is paid from one prepayment: the rest comes from the same one as the first part.
        """
        if invoice.status not in ("issued", "sent", "overdue") or invoice.is_settled or not self.module_on:
            return None
        if invoice.outstanding_amount <= 0:
            return None
        draws = self.prepayments.draws(invoice.id)
        return self.find_for(invoice, only=draws[0].prepayment_id if draws else None)

    def pay(self, invoice: Invoice, actor_id: Optional[int]) -> Dict[str, Any]:
        """Pay an issued invoice from the client's prepayment, for example when more money came."""
        lock_invoice(invoice)
        prepayment = self.payable_from(invoice)
        if prepayment is None:
            return self._nothing_to_pay_from()
        invoice.prepayment_id = prepayment.id
        amount = self.draw(invoice, actor_id)
        if not amount:  # somebody has just taken the last money
            return self._nothing_to_pay_from()
        paid = money_text(amount, prepayment.currency_code)
        return {"success": True, "message": _("%(amount)s is paid from the prepayment.", amount=paid)}

    def give_back(self, invoice: Invoice, actor_id: Optional[int]) -> Dict[str, Any]:
        """Return the money of an issued invoice to the prepayment: the client owes the invoice again."""
        lock_invoice(invoice)
        error = self._later_draw_error(invoice, actor_id)
        if error:
            return error
        returned = self.release(invoice, actor_id)
        if not returned:
            return refused("nothing_to_return", _("This invoice is not paid from a prepayment."))
        invoice.prepayment_drawn = invoice.prepayment_amount_due = invoice.prepayment_balance_after = None
        back = money_text(returned, payment_currency(None, invoice))
        return {"success": True, "message": _("%(amount)s is returned to the prepayment.", amount=back)}

    def _paid_from(self, invoice: Invoice) -> Optional[Prepayment]:
        """Return the prepayment that the issued invoice is paid from now, or None."""
        draws = self.prepayments.draws(invoice.id)
        return db.session.get(Prepayment, draws[0].prepayment_id) if draws else None

    def may_move_money(self, invoice: Invoice, user: User) -> bool:
        """Whether the person may pay the issued invoice from its prepayment, or give that money back."""
        return _may_see_money(user, invoice, self._paid_from(invoice) or self.payable_from(invoice))

    def issued_info(self, invoice: Invoice, user: User) -> Optional[IssuedPrepayment]:
        """Return what the page of an issued invoice says about the prepayment, or None."""
        if invoice.status == "draft" or not self.module_on:
            return None
        paid_from, payable_from = self._paid_from(invoice), self.payable_from(invoice)
        prepayment = paid_from or payable_from
        if prepayment is None:
            return None
        info = IssuedPrepayment(prepayment.currency_code, paid=bool(paid_from))
        if not _may_see_money(user, invoice, prepayment):
            return info
        amount = invoice.prepaid_amount
        return info._replace(
            amount=amount,
            left=invoice.prepayment_balance_after if amount == invoice.prepayment_drawn else None,
            available=PrepaymentService().balance(prepayment) if payable_from else None,
        )

    def issued_message(self, invoice: Invoice, amount: Decimal, user: User) -> str:
        """Return what to say when issuing the invoice took this amount."""
        if not self.may_move_money(invoice, user):
            return _("The invoice is paid from the prepayment.")
        return _("%(amount)s is paid from the prepayment.", amount=money_text(amount, payment_currency(None, invoice)))

    def cancel_effect(self, invoice: Invoice, user: User) -> str:
        """Return what cancelling the invoice does with the money of a prepayment; empty when none was taken."""
        prepayment = self._paid_from(invoice) if invoice.status != "draft" else None
        if prepayment is None:
            return ""
        if not _may_see_money(user, invoice, prepayment):
            return _("the money goes back to the prepayment")
        back = money_text(invoice.prepaid_amount, prepayment.currency_code)
        return _("%(amount)s goes back to the prepayment", amount=back)

    # A payment of the client above what is owed

    def split_payment(self, invoice: Invoice, amount: Decimal) -> Tuple[Decimal, Decimal]:
        """Divide what the client paid into the part that the invoice needs, and the extra. The invoice is held.

        An amount marked as paid by hand is not money that came in, so only the payments count.
        """
        amount, paid = round_money(amount), PaymentService().payment_rows(invoice)
        part = min(amount, max(ZERO, invoice.outstanding_amount + (invoice.amount_paid or ZERO) - paid))
        return part, amount - part

    def record_extra(self, invoice: Invoice, part: Decimal, extra: Decimal, day: date, user: User) -> Dict[str, Any]:
        """Record the extra in the prepayment that fits the invoice, otherwise in a new one for all projects.

        Only for who may move the money of that prepayment. When it is refused, the caller saves nothing.
        """
        service, currency = PrepaymentService(), payment_currency(None, invoice)
        prepayment, target = self.find_for(invoice, or_empty=True), Target(currency, None)
        if not self.module_on or not _may_see_money(user, invoice, prepayment):
            message = _(
                "You may not record a prepayment for this invoice. Nothing is saved. Without the tick, the whole "
                "amount is recorded as the payment."
            )
            return refused("forbidden", message)
        data = ReceiptData(
            received_on=day,
            amount=str(extra),
            client_entity_id=invoice.client_entity_id,
            billing_entity_id=invoice.billing_entity_id,
            reference=invoice.display_number,
        )
        if prepayment:
            result = service.add(prepayment, RECEIPT, data, user.id)
        elif target in service.targets(invoice.client, user):
            result = service.create(invoice.client, target, data, user.id)
        else:
            message = _("A prepayment in %(currency)s cannot be started for this client.", currency=currency)
            result = refused("no_prepayment", message)
        amount, project = money_text(extra, currency), prepayment and prepayment.project
        if result["success"]:
            message = _("%(amount)s is recorded as a prepayment for all projects.", amount=amount)
            if project:
                message = _("%(amount)s is recorded as a prepayment for %(name)s.", amount=amount, name=project.name)
        elif result["error"] == "duplicate":  # the payment was deleted and is entered again, its extra stayed
            message = _(
                "The extra %(amount)s is already recorded as a prepayment. Nothing is saved. Enter only %(part)s here.",
                amount=amount,
                part=money_text(part, currency),
            )
        else:
            message = _(
                "%(reason)s Nothing is saved. Enter only %(part)s here, and record the rest on the page of the client.",
                reason=result["message"],
                part=money_text(part, currency),
            )
        return {**result, "message": message}

    # Helpers

    @staticmethod
    def _nothing_to_pay_from() -> Dict[str, Any]:
        message = _("The client has no prepayment with money left that this invoice can be paid from.")
        return refused("prepayment_not_applicable", message)

    def _later_draw_error(self, invoice: Invoice, actor_id: Optional[int]) -> Optional[Dict[str, Any]]:
        """Why the money cannot go back: the PDF of a later invoice says how much was left after this one."""
        prepayment = self._paid_from(invoice)
        if prepayment is None:
            return None
        self.prepayments.hold(prepayment)
        later = self.prepayments.later_paid_invoice(prepayment.id, invoice.id)
        if later is None:
            return None
        actor = db.session.get(User, actor_id) if actor_id else None
        is_open = actor and (actor.is_admin or later.created_by == actor.id)
        message = _(
            "%(invoice)s is paid from the same prepayment after this one and says how much was left. Create a "
            "credit note for this invoice, or correct the amount on the next one.",
            invoice=_("Invoice %(number)s", number=later.invoice_number) if is_open else _("Another invoice"),
        )
        return refused("later_prepayment_draws", message)

    def _give_back(self, invoice: Invoice, amount: Decimal, actor_id: Optional[int]) -> Decimal:
        """Give ``amount`` of what was taken back. The rest is taken again in the same step, so it never runs short."""
        if amount <= 0:
            return ZERO
        draws = self.prepayments.draws(invoice.id)
        prepayment_id, last_day = draws[-1].prepayment_id, draws[-1].payment_date
        self.prepayments.hold(db.session.get(Prepayment, prepayment_id))
        rows = PaymentService().payment_rows(invoice)
        keep = invoice.prepaid_amount - amount
        for draw in draws:
            draw.status = "refunded"
        if keep:
            self._add_payment(invoice, prepayment_id, keep, last_day, actor_id)
        PaymentService().apply_payment_change(invoice, rows, actor_id, rollback_on_number_error=False)
        return amount

    @staticmethod
    def _add_payment(invoice: Invoice, prepayment_id: int, amount: Decimal, day: date, actor_id: Optional[int]) -> None:
        payment = Payment(
            invoice_id=invoice.id,
            prepayment_id=prepayment_id,
            amount=amount,
            currency=payment_currency(None, invoice),
            payment_date=day,
            method="prepayment",
            status="completed",
            received_by=actor_id or invoice.created_by,  # a job has nobody signed in
        )
        payment.calculate_net_amount()
        db.session.add(payment)
