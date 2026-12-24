"""Hours, expenses and project costs of an invoice in the currency of the invoice.

An invoice keeps the exchange rates it uses in ``Invoice.fx_rates``: for each currency how much of the invoice's
currency one unit costs, so an amount is always multiplied by it. Once issued, an invoice never looks for a rate.
``None`` means that nothing is converted, ``{}`` that no rate has been needed so far. A rate that is missing is never
taken as one to one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from flask_babel import gettext as _
from sqlalchemy.orm import joinedload

from app import db
from app.models import Client, Expense, Invoice, InvoiceItem, InvoiceTimeLink, Project, ProjectCost, TimeEntry
from app.models.currency import parse_rate, short_rate
from app.services.currency_service import CurrencyService
from app.services.invoice_time_service import InvoiceTimeError
from app.services.payment_service import MAX_AMOUNT, lock_invoice
from app.utils.hour_rates import RateTable
from app.utils.invoice_currency import at_invoice_rate, line_amount, stored_currency
from app.utils.invoice_time_entry_items import EntryRate

# A rate is divided once and kept with more digits than any published rate has
DIGITS = Context(prec=16)


class ConversionError(InvoiceTimeError):
    """An invoice cannot take an amount: ``code``, ``message`` and ``details`` are for a program, ``text`` for people."""

    def __init__(self, code: str, message: str, text: str, details: Optional[Dict[str, Any]] = None):
        self.code, self.message, self.text, self.details = code, message, text, details
        super().__init__(message)


class FxRateMissing(ConversionError):
    """There is no exchange rate for the day of the invoice, so a person has to enter it."""

    def __init__(self, codes: List[str], fx: InvoiceFx, error: Optional[str]):
        """``error``: what is wrong with the rate that was entered in step 1."""
        self.codes = codes
        self.found = fx.rates  # those of the other currencies
        names, day = ", ".join(codes), fx.day.isoformat()
        text = _(
            "No exchange rate from %(codes)s to %(currency)s on %(day)s.", codes=names, currency=fx.currency, day=day
        )
        where = _("Enter it in Exchange rates.") if fx.typed is None else _("Enter it below.")
        super().__init__(
            "fx_rate_missing",
            f"No exchange rate from {names} to {fx.currency} on {day}",
            error or f"{text} {where}",
            {"from": codes, "to": fx.currency, "date": day},
        )


class CurrencyMissing(ConversionError):
    """The currency of an hourly rate is not known: neither one to one nor converted would be right."""

    def __init__(self, owner: Any):
        if isinstance(owner, Client):
            kind, text = "client", _("Set the currency of the client %(name)s first.", name=owner.name)
        else:
            kind = "project"
            text = _("Set the currency of the project %(name)s or of its client first.", name=owner.name)
        message = f"The {kind} of these amounts has no currency, so they cannot be converted"
        super().__init__("currency_missing", message, text, {f"{kind}_id": owner.id})


def rate_entry(code: str, currency: str, rate: Decimal, day: date) -> Dict[str, Any]:
    """How an invoice keeps a rate that was found; ``day``: when it was published.

    The text is the way banks publish the pair, with the larger number: ``1 USD = 2.5857 GEL``.
    """
    base, quote, shown = (currency, code, 1 / rate) if rate < 1 else (code, currency, rate)
    text = f"1 {base} = {short_rate(shown)} {quote}"
    return {"rate": f"{DIGITS.plus(rate):f}", "text": text, "on": day.isoformat(), "set": False}


@dataclass
class TypedRate:
    """An exchange rate a person entered for one invoice only: ``number`` for one unit of ``base``."""

    number: str
    base: str
    confirmed: bool = False
    # A rate far from the nearest known one has to be confirmed: a misplaced decimal point is easy to miss
    unusual: bool = False
    error: Optional[str] = None
    # As the invoice keeps it; None when it cannot be used
    entry: Optional[Dict[str, Any]] = None

    def check(self, code: str, currency: str, day: date) -> Optional[Dict[str, Any]]:
        """Return ``entry``, or say in ``error`` why the rate from ``code`` into ``currency`` cannot be used."""
        if self.entry:
            return self.entry
        rate = parse_rate(self.number.replace(",", "."))
        if rate is None:
            self.error = _("Enter a number greater than 0 and below 10,000,000,000.")
            return None
        other = currency if self.base == code else code
        text = f"1 {self.base} = {rate.normalize():f} {other}"
        nearest = CurrencyService.unusual_change(self.base, other, day, rate, ask_bank=True)
        rate = rate if self.base == code else 1 / rate
        self.unusual = nearest is not None
        if nearest and not self.confirmed:
            self.error = _("This differs by more than 10%% from the rate of %(day)s: %(rate)s.", **nearest)
        else:
            self.entry = {"rate": f"{DIGITS.plus(rate):f}", "text": text, "on": None, "set": True}
        return self.entry


def entered_rates(invoice: Invoice) -> Dict[str, TypedRate]:
    """The rates a person entered for this invoice, as step 1 shows them again."""
    typed = {}
    for code, rate in (invoice.fx_rates or {}).items():
        if rate["set"]:
            _one, base, _equals, number, _other = rate["text"].split()
            typed[code] = TypedRate(number, base, confirmed=True, entry=rate)
    return typed


def _record(entry: Any) -> Any:
    """The time entry of an entry with billable hours; an expense or a cost as it is."""
    return getattr(entry, "entry", entry)


def _owner(record: Any) -> Any:
    """Who says what currency a record's hourly rate is in: its project, or the client when it has none."""
    return record.project or getattr(record, "client", None)


def _currency_of(owner: Any) -> Optional[str]:
    return owner.effective_currency if isinstance(owner, Project) else owner.currency_code


def draft_amounts(invoice: Invoice, again: bool = False) -> Tuple[Any, ...]:
    """What the total of a draft is made of; ``again`` reads it from the database once more."""
    lines, expenses = (query.populate_existing() if again else query for query in (invoice.items, invoice.expenses))
    return (
        (invoice.currency_code, invoice.issue_date, invoice.fx_rates, invoice.discount_amount),
        {line.id: (line.quantity, line.unit_price, line.discount_amount) for line in lines},
        {expense.id: (expense.amount, expense.tax_amount, expense.currency_code) for expense in expenses},
    )


def hold_draft(invoice: Invoice, amounts: Tuple[Any, ...]) -> None:
    """Hold a draft until the transaction ends, or raise ``draft_changed`` when it is no longer what was read.

    A bank may take seconds to answer, so rates are looked for before this and everything is written after it.
    """
    lock_invoice(invoice)
    if invoice.status != "draft" or draft_amounts(invoice, again=True) != amounts:
        raise ConversionError(
            "draft_changed",
            "The draft was changed or issued meanwhile. Read it again and repeat the change",
            _("Somebody else changed this draft meanwhile, so nothing was saved. Open it again and repeat the change."),
        )


class InvoiceFx:
    """The exchange rates of one invoice. A rate is looked up once and then stays with the invoice."""

    # The draft that keeps the rates found from now on; a caller of its own keeps those of a new invoice
    invoice: Optional[Invoice] = None

    def __init__(
        self,
        currency: str,
        day: date,
        rates: Optional[Dict[str, Dict]],
        typed: Optional[Dict[str, TypedRate]] = None,
        ask_bank: bool = True,
    ):
        self.currency, self.day, self.ask_bank = currency, day, ask_bank
        self.typed = typed  # None where a person cannot enter one
        self.rates = None if rates is None else dict(rates)

    @classmethod
    def for_new(
        cls,
        currency: str,
        day: date,
        records: Iterable[Any],
        typed: Optional[Dict[str, TypedRate]] = None,
        ask_bank: bool = True,
    ) -> InvoiceFx:
        """The rates of a new invoice that bills these time entries, expenses and costs."""
        records = [_record(record) for record in records]
        fx = cls(currency, day, {} if cls.decide_conversion(records, currency) else None, typed, ask_bank)
        fx.ensure_for(records)
        return fx

    @classmethod
    def for_draft(cls, invoice: Invoice, records: Iterable[Any], codes: Iterable[str] = ()) -> InvoiceFx:
        """The rates of a draft that gets these time entries, expenses and costs, or amounts in ``codes``.

        The draft keeps the rates and is held from now on (``hold_draft``). One that converts nothing yet starts to
        when it gets something in another currency, its clients and projects have currencies and all it bills is in
        its own. Otherwise its amounts were added as they are, and a person decides (see ``DraftCurrencyChange``).
        """
        records = [_record(record) for record in records]
        amounts = draft_amounts(invoice) if invoice.id else None
        fx = cls(invoice.currency_code, invoice.issue_date, invoice.fx_rates)
        if fx.rates is None and in_other_currency(records, fx.currency):
            billed = billed_records(invoice)
            if cls.decide_conversion([*records, *billed], fx.currency) and not other_currencies(billed, fx.currency):
                fx.rates = {}
        fx.ensure_for(records, codes)
        if amounts:
            hold_draft(invoice, amounts)
        # The draft keeps these rates now, and through ``ensure`` those found while its lines are written
        fx.invoice = invoice
        if fx.rates is not None:
            invoice.fx_rates = dict(fx.rates)
        return fx

    @staticmethod
    def decide_conversion(records: Iterable[Any], currency: str, project: Optional[Project] = None) -> bool:
        """Whether amounts are converted: every client and project of the records, or ``project``, has a currency.

        When only some have one, their amounts can stay as they are if they are in the invoice's currency. If not,
        the currency of the others has to be filled in first.
        """
        owners = {owner for owner in map(_owner, records) if owner} or {owner for owner in (project,) if owner}
        without = sorted((owner for owner in owners if not _currency_of(owner)), key=lambda owner: owner.name)
        if not without:
            return bool(owners)
        if {_currency_of(owner) for owner in owners} - {None, currency}:
            raise CurrencyMissing(without[0])
        return False

    def ensure_for(self, records: Iterable[Any], codes: Iterable[str] = ()) -> None:
        """``ensure`` for what these records need. Call it before anything is written: a bank may take seconds."""
        if self.rates is not None:
            self.ensure({*self.currencies(records), *codes})

    def currencies(self, records: Iterable[Any]) -> set:
        """The currencies of these expenses and costs and of the hourly rates of these time entries."""
        entries, codes = _entries_and_codes(records)
        return codes | self._rate_currencies(entries, RateTable(entry.project_id for entry in entries))

    def ensure(self, codes: Iterable[Optional[str]]) -> None:
        """Have a rate for each of these currencies, or raise FxRateMissing."""
        if self.rates is None:
            return
        missing, errors = [], []
        needed = {stored_currency(code) for code in codes if code} - {self.currency} - set(self.rates)
        for code in sorted(needed):
            typed = (self.typed or {}).get(code)
            if typed:
                entry = typed.check(code, self.currency, self.day)
                errors += [typed.error] if typed.error else []
            else:
                found = CurrencyService.find_rate(code, self.currency, self.day, self.ask_bank)
                entry = found and rate_entry(code, self.currency, found.rate, found.published_on or self.day)
            if entry:
                self.rates[code] = entry
            else:
                missing.append(code)
        if missing:
            raise FxRateMissing(missing, self, next(iter(errors), None))
        if self.invoice is not None and self.invoice.fx_rates != self.rates:
            self.invoice.fx_rates = dict(self.rates)

    def convert(self, amount: Any, code: Optional[str]) -> Decimal:
        """An amount in the currency of the invoice, to the cent."""
        return at_invoice_rate(amount, code, self.currency, self.rates)

    def check_amounts(self, lines: Iterable[InvoiceItem], records: Iterable[Any] = ()) -> None:
        """Refuse converted lines, and expenses among the records, that do not fit. Call it before they are written."""
        if self.rates is not None:
            lines, expenses = list(lines), [record for record in records if isinstance(record, Expense)]
            total = sum((line_amount(line, self.rates) for line in lines), Decimal("0"))
            total += sum(self.convert(expense.total_amount, expense.currency_code) for expense in expenses)
            if max([total, *(line.unit_price for line in lines)]) >= MAX_AMOUNT:
                message = "The amounts are too large in the currency of the invoice"
                text = _("The amounts are too large in %(code)s. Check the exchange rate.", code=self.currency)
                raise ConversionError("amount_too_large", message, text)

    def entry_rates(
        self, entries: Iterable[Any], rates: Optional[RateTable] = None
    ) -> Optional[Callable[[TimeEntry], EntryRate]]:
        """Hourly rates of these entries in the currency of the invoice; without conversion ``rates`` as they are."""
        if self.rates is None:
            return rates
        entries = [_record(entry) for entry in entries]
        table = rates or RateTable(entry.project_id for entry in entries)
        self.ensure(self._rate_currencies(entries, table))

        def converted(entry: TimeEntry) -> EntryRate:
            rate = table(entry)
            if not rate.found:
                return rate
            return EntryRate(self.convert(rate.rate, self.rate_currency(entry, rate)), True, self.currency)

        return converted

    def _rate_currencies(self, entries: Iterable[TimeEntry], table: RateTable) -> set:
        rates = ((entry, table(entry)) for entry in entries)
        return {self.rate_currency(entry, rate) for entry, rate in rates if rate.found}

    def rate_currency(self, entry: TimeEntry, rate: EntryRate) -> str:
        """The currency of an entry's rate. Only a client's rate may have none, next to a project that has one."""
        if rate.currency:
            return rate.currency
        project = entry.project
        if project is not None and project.effective_currency == self.currency:
            return self.currency
        raise CurrencyMissing(
            project if project is not None and not project.effective_currency else entry_client(entry)
        )


def ensure_billed_rate(record: Any, code: str) -> None:
    """Before an expense or a cost gets this currency: hold the draft that bills it and have a rate, or raise."""
    invoice = db.session.get(Invoice, record.invoice_id) if record.invoice_id else None
    if invoice is not None and invoice.status == "draft":
        InvoiceFx.for_draft(invoice, [], [code])


def _entries_and_codes(records: Iterable[Any]) -> Tuple[List[TimeEntry], set]:
    """The time entries among the records, and the currencies of the expenses and costs."""
    records = list(records)
    codes = {stored_currency(record.currency_code) for record in records if not isinstance(record, TimeEntry)}
    return [record for record in records if isinstance(record, TimeEntry)], codes


def in_other_currency(records: Iterable[Any], currency: str) -> bool:
    """Whether one of the records, or the project or client it belongs to, is in another currency than the invoice."""
    records = list(records)
    _entries, codes = _entries_and_codes(records)
    codes |= {_currency_of(owner) for owner in map(_owner, records) if owner}
    return bool(codes - {None, currency})


def entry_client(entry: TimeEntry) -> Client:
    """The client of a time entry, also when it is logged on a project."""
    return entry.project.client_obj if entry.project is not None else entry.client


def active_time_links(invoice: Invoice) -> Any:
    """Query of the links between the time entries and the lines that bill them, at a price nobody typed by hand."""
    loaded = joinedload(InvoiceTimeLink.time_entry).joinedload(TimeEntry.project)
    return (
        InvoiceTimeLink.query.options(loaded)
        .join(InvoiceItem, InvoiceTimeLink.invoice_item_id == InvoiceItem.id)
        .filter(
            InvoiceTimeLink.invoice_id == invoice.id,
            InvoiceTimeLink.released_at.is_(None),
            InvoiceItem.price_edited.is_(False),
        )
    )


def billed_records(invoice: Invoice) -> List[Any]:
    """The time entries, expenses and project costs whose amounts are on the invoice: not under a price of its own."""
    if invoice.id is None:
        return []
    entries = [link.time_entry for link in active_time_links(invoice)]
    costs = ProjectCost.query.join(InvoiceItem, ProjectCost.invoice_item_id == InvoiceItem.id).filter(
        ProjectCost.invoice_id == invoice.id, InvoiceItem.price_edited.is_(False)
    )
    return [*entries, *Expense.query.filter(Expense.invoice_id == invoice.id).all(), *costs.all()]


def used_rates(invoice: Invoice) -> Dict[str, Dict]:
    """The exchange rates of what the invoice bills now, for its client to see. It keeps no others once issued."""
    rates = invoice.fx_rates or {}
    if rates and invoice.status == "draft":
        used = other_currencies(billed_records(invoice), invoice.currency_code)
        rates = {code: rate for code, rate in rates.items() if code in used}
    return rates


def not_converted_warning(invoice: Invoice) -> List[str]:
    """What to say about a draft that bills amounts one to one although its projects or clients have a currency:
    one text, or none."""
    billed = billed_records(invoice) if invoice.fx_rates is None else []
    codes = ", ".join(other_currencies(billed, invoice.currency_code))
    if not codes or not any(_currency_of(owner) for owner in map(_owner, billed) if owner):
        return []
    return [
        _(
            "Amounts in %(codes)s were added without conversion. Convert them in step 1 of the invoice.",
            codes=codes,
        )
    ]


def other_currencies(records: Iterable[Any], currency: str) -> List[str]:
    """Currencies of the hourly rates, expenses and costs that are not the currency of their invoice."""
    entries, codes = _entries_and_codes(records)
    table = RateTable(entry.project_id for entry in entries)
    return sorted((codes | {table(entry).currency for entry in entries}) - {None, stored_currency(currency)})
