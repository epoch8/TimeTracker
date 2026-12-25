"""Currency choice for invoices created and edited in the web UI.

An invoice keeps its own currency_code. The create form offers a currency list and pre-selects the
currency of the client's latest invoice, falling back to Settings.currency, so a client billed in EUR
keeps getting EUR invoices while the global default stays e.g. USD.
"""

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

from babel.numbers import is_currency
from flask_babel import gettext as _

from app import db
from app.constants import SUPPORTED_CURRENCIES

CENT = Decimal("0.01")
_CODE = re.compile(r"^[A-Z]{3}$")
_COMMON = (*SUPPORTED_CURRENCIES, "GEL")


def normalize_currency_code(value):
    """Return an ISO-4217-looking code (3 letters, upper case) or None."""
    code = (value or "").strip().upper()
    return code if _CODE.match(code) else None


def clean_currency_code(value: Any) -> Optional[str]:
    """Currency code to store: in upper case, None when it is left empty.

    Raises ValueError for a code that is not a currency, such as UDS. Only for new values: codes that are
    stored already are read with ``normalize_currency_code``, which accepts any three letters.
    """
    if value is None or not str(value).strip():
        return None
    code = normalize_currency_code(str(value))
    if not is_currency(code):
        raise ValueError("Currency must be a known code of three letters")
    return code


def stored_currency(code: Optional[str]) -> Optional[str]:
    """A currency code as it was stored, in upper case: programs may have sent it as ``usd``."""
    return normalize_currency_code(code) or code


def settings_currency(settings):
    return normalize_currency_code(getattr(settings, "currency", None)) or "USD"


def currency_choices(settings, extra=()):
    """Codes for a currency select: active Currency rows, codes already used on invoices, expenses,
    projects and clients, the common ones, the global setting and any extra codes (e.g. the invoice
    being edited). Sorted, unique."""
    from app.models import Client, Currency, Expense, Invoice, Project

    codes = {settings_currency(settings), *_COMMON}
    codes.update(c for c in extra if normalize_currency_code(c))
    try:
        codes.update(code for (code,) in db.session.query(Currency.code).filter(Currency.is_active.is_(True)).all())
    except Exception:
        db.session.rollback()
    used = [db.session.query(model.currency_code) for model in (Invoice, Expense, Project, Client)]
    codes.update(code for (code,) in used[0].union(*used[1:]).all() if code)
    return sorted(c for c in codes if normalize_currency_code(c))


def currency_options(selected: Optional[str] = None) -> List[str]:
    """``currency_choices`` for templates; the selected code is always among them."""
    from app.models import Settings

    return currency_choices(Settings.get_settings(), extra=[selected])


def at_invoice_rate(amount: Any, code: Optional[str], currency: str, rates: Optional[Dict[str, Dict]]) -> Decimal:
    """An amount in the currency of an invoice, at the rates kept with it (``Invoice.fx_rates``) and to the cent.

    Without ``rates`` the invoice converts nothing. A rate that is missing raises: it is never taken as one to one.
    """
    amount, code = Decimal(str(amount or 0)), stored_currency(code)
    if rates is None or code == currency or not amount:
        return amount
    if code not in rates:
        raise ValueError(f"No exchange rate from {code} to {currency} on this invoice")
    return round_money(amount * Decimal(rates[code]["rate"]))


def amount_if_known(amount: Any, code: Optional[str], currency: str, rates: Optional[Dict[str, Dict]]) -> Any:
    """``at_invoice_rate`` to show an amount: None while the invoice has no rate for its currency."""
    known = rates is None or stored_currency(code) in {currency, *rates}
    return at_invoice_rate(amount, code, currency, rates) if known else None


def line_amount(item: Any, rates: Optional[Dict[str, Dict]]) -> Decimal:
    """Net amount of an invoice line. An invoice with ``rates`` adds up lines rounded to the cent, as it prints them."""
    amount = getattr(item, "line_net", None)
    if amount is None:
        amount = getattr(item, "total_amount", None) or 0
    if rates is None:
        return amount
    return round_money(Decimal(amount))


class BilledExpense:
    """An expense as its invoice bills it: the amounts in the currency of the invoice, all else as in the expense."""

    def __init__(self, expense: Any, currency: str, rates: Dict[str, Dict]):
        self._expense = expense
        self.currency_code = currency
        self.total_amount = at_invoice_rate(expense.total_amount, expense.currency_code, currency, rates)
        self.tax_amount = at_invoice_rate(expense.tax_amount, expense.currency_code, currency, rates)
        # What is left, so that the parts add up to the total
        self.amount = self.total_amount - self.tax_amount

    def __getattr__(self, name: str) -> Any:
        return getattr(self._expense, name)


class BilledExpenses(list):
    """The expenses of an invoice. A PDF template of one's own may use it as the relationship that it stands for."""

    def all(self) -> "BilledExpenses":
        """Return the expenses themselves."""
        return self

    def count(self, *values: Any) -> int:
        """Return how many expenses there are."""
        return super().count(*values) if values else len(self)

    def first(self) -> Any:
        """Return the first expense, or None."""
        return self[0] if self else None


def billed_expenses(invoice: Any, expenses: Any = None) -> BilledExpenses:
    """The expenses of an invoice, or the given ones, with their amounts in the currency of the invoice."""
    expenses = getattr(invoice, "expenses", None) if expenses is None else expenses
    rates = getattr(invoice, "fx_rates", None)
    if expenses is None or rates is None:
        return BilledExpenses(expenses if expenses is not None else [])
    return BilledExpenses(BilledExpense(expense, invoice.currency_code, rates) for expense in expenses)


class PrintedRate(NamedTuple):
    """An exchange rate as an invoice prints it. One that a person entered has no ``day``."""

    text: str
    day: Optional[date]

    def __str__(self) -> str:
        rate = f"{self.text} ({self.day:%d.%m.%Y})" if self.day else self.text
        return _("Exchange rate: %(rate)s", rate=rate)


def default_currency_for_client(client_id, settings, projects=()):
    """Currency of the client's latest invoice, else the one that all of these projects are in, else the client's,
    else the global setting."""
    from app.models import Client, Invoice

    if client_id:
        row = (
            db.session.query(Invoice.currency_code)
            .filter(Invoice.client_id == client_id, Invoice.currency_code.isnot(None))
            .order_by(Invoice.issue_date.desc(), Invoice.id.desc())
            .first()
        )
        if row and normalize_currency_code(row[0]):
            return row[0]
    client = db.session.get(Client, client_id) if client_id else None
    return currency_of_projects(client, projects) or settings_currency(settings)


def currency_of_projects(client: Any, projects: Any) -> Optional[str]:
    """The currency that all of these projects are in, else the client's; None when neither is filled in."""
    codes = {project.effective_currency for project in projects}
    return (codes.pop() if len(codes) == 1 else None) or (client.currency_code if client is not None else None)


def default_currencies_by_client(settings):
    """{client_id: currency of that client's latest invoice} (latest by issue date, then id)."""
    from app.models import Invoice

    rows = (
        db.session.query(Invoice.client_id, Invoice.currency_code)
        .filter(Invoice.client_id.isnot(None), Invoice.currency_code.isnot(None))
        .order_by(Invoice.issue_date.asc(), Invoice.id.asc())
        .all()
    )
    out = {}
    for cid, code in rows:  # later rows win
        if normalize_currency_code(code):
            out[cid] = code
    return out


def chosen_currency(code: Optional[str]) -> Optional[str]:
    """The currency that a person chose for a total, or None if it is not one that the pages offer."""
    from app.models import Settings

    code = normalize_currency_code(code)
    return code if code and code in currency_choices(Settings.get_settings()) else None


def _currency_of(row: Any) -> str:
    return (row.currency_code or "EUR").strip().upper() or "EUR"


def round_money(amount: Decimal) -> Decimal:
    """Round to the cent, half up: how the database stores the amounts of an invoice."""
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def sum_by_currency(invoices, amounts):
    """Add up invoice amounts per currency; amounts in different currencies are never added together.

    ``amounts``: ``{name: function(invoice) -> amount}``. Returns ``{code: {name: Decimal}}`` sorted by
    code. Next to other currencies, one whose amounts are all zero (a draft with no lines yet) is left out.
    """
    totals = {}
    for invoice in invoices:
        code = _currency_of(invoice)
        row = totals.setdefault(code, {name: Decimal("0") for name in amounts})
        for name, amount_of in amounts.items():
            amount = amount_of(invoice)
            row[name] += Decimal(str(0 if amount is None else amount))
    if len(totals) > 1:
        totals = {code: row for code, row in totals.items() if any(row.values())}
    return {code: totals[code] for code in sorted(totals)}


class CurrencyTotal(NamedTuple):
    """Amounts in several currencies added up in one of them.

    ``amounts`` is None when a rate is missing: there is no total then, and ``missing`` names the currencies and days.
    Not ``converted``: all amounts are in this currency anyway, so the total is the one of ``sum_by_currency``.
    ``chosen`` is the ``chosen_currency``: links and forms of a page keep this one, not what is in the address.
    """

    currency: str
    amounts: Optional[Dict[str, Decimal]]
    missing: List[Tuple[str, date]]
    converted: bool
    chosen: Optional[str] = None


def sum_in_currency(
    rows: Iterable[Any],
    amounts: Dict[str, Callable[[Any], Any]],
    day_of: Callable[[Any], Optional[date]],
    currency: Optional[str] = None,
) -> CurrencyTotal:
    """Add up amounts in one currency, each at the exchange rate of its own day and rounded to the cent.

    ``rows`` and ``amounts`` are those of ``sum_by_currency``, ``day_of`` gives the day of a row; for a day to come it
    is the rate of today. ``currency`` is what a person chose. If it is empty or not offered, the total is in the one
    of all rows, or in the one of Settings. Rates are looked for only if something has to be converted.
    """
    from app.models import Settings
    from app.services.currency_service import CurrencyService

    today = CurrencyService.today()
    parts = []
    for row in rows:
        values = {name: Decimal(str(amount_of(row) or 0)) for name, amount_of in amounts.items()}
        if any(values.values()):
            parts.append((_currency_of(row), min(day_of(row) or today, today), values))

    codes = {code for code, _day, _values in parts}
    chosen = chosen_currency(currency)
    target = chosen or (next(iter(codes)) if len(codes) == 1 else settings_currency(Settings.get_settings()))

    needed = {(code, day) for code, day, _values in parts if code != target}
    rates = CurrencyService.find_rates(needed, target)
    missing = sorted(needed - set(rates))
    if missing:
        return CurrencyTotal(target, None, missing, True, chosen)
    total = dict.fromkeys(amounts, Decimal("0"))
    for code, day, values in parts:
        for name, amount in values.items():
            if code != target:
                amount = round_money(amount * rates[code, day].rate)
            total[name] += amount
    return CurrencyTotal(
        target, {name: round_money(amount) for name, amount in total.items()}, [], bool(needed), chosen
    )


def single_currency_totals(by_currency, names):
    """The amounts of ``sum_by_currency`` as single numbers: 0 with no amounts, None with several currencies."""
    if len(by_currency) > 1:
        return {name: None for name in names}
    row = next(iter(by_currency.values()), {})
    return {name: row.get(name, Decimal("0")) for name in names}


def currency_totals_json(by_currency: Dict[str, Dict[str, Decimal]], names: Iterable[str]) -> Dict[str, Any]:
    """Totals of ``sum_by_currency`` for a JSON answer: ``single_currency_totals`` next to ``by_currency``."""

    def numbers(row: Dict[str, Optional[Decimal]]) -> Dict[str, Optional[float]]:
        return {name: None if amount is None else float(round(amount, 2)) for name, amount in row.items()}

    return {
        **numbers(single_currency_totals(by_currency, names)),
        "by_currency": {code: numbers(row) for code, row in by_currency.items()},
    }


def currency_total_json(total: CurrencyTotal) -> Dict[str, Any]:
    """A total of ``sum_in_currency`` for a JSON answer, next to ``currency_totals_json``."""
    amounts = total.amounts
    return {
        "total_currency": total.currency,
        "total": None if amounts is None else {name: float(amount) for name, amount in amounts.items()},
        "missing_rates": [{"currency": code, "date": day.isoformat()} for code, day in total.missing],
    }
