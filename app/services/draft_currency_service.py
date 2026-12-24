"""Another currency, date or exchange rate for a draft invoice.

Hours, project costs and expenses that nobody edited are converted again from their own amounts, so nothing is lost on
the way through a third currency. What was typed by hand is an amount in the currency of the invoice: it is multiplied
by the rate of the old currency, and another date leaves it as it is.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.models import Expense, Invoice, InvoiceItem
from app.services.currency_service import CurrencyService
from app.services.invoice_costs_service import InvoiceCostsService, cost_amount
from app.services.invoice_fx_service import (
    DIGITS,
    InvoiceFx,
    TypedRate,
    active_time_links,
    billed_records,
    draft_amounts,
    hold_draft,
    in_other_currency,
    other_currencies,
    rate_entry,
    used_rates,
)
from app.services.invoice_goods_service import InvoiceGoodsService
from app.services.invoice_time_service import LINE_KIND_COST, LINE_KIND_TIME, InvoiceTimeService
from app.utils.hour_rates import RateTable
from app.utils.invoice_currency import at_invoice_rate, line_amount


class DraftCurrencyChange:
    """What a draft comes to in another currency, on another date or at other exchange rates.

    Making one only reads. It raises FxRateMissing or CurrencyMissing while an amount cannot be converted. ``amount``
    is the net amount that a line will have. To save it, ``hold`` the draft before anything is written and ``apply``.
    """

    def __init__(
        self,
        invoice: Invoice,
        currency: str,
        day: date,
        records: Optional[Iterable[Any]] = None,
        typed: Optional[Dict[str, TypedRate]] = None,
        renew: bool = False,
        rebuilt: Iterable[str] = (),
    ):
        """``records``: the time entries, expenses and costs the draft will bill, by default those it bills now.

        ``typed``: the rates entered in step 1; without it those entered before stay. ``renew``: take the rates that
        are saved in Exchange rates now, and convert amounts that were added without conversion. ``rebuilt``: the
        kinds of lines that the caller builds again from ``records``, so the old ones need no rate.
        """
        self.invoice, self.old_currency = invoice, invoice.currency_code
        self._read = draft_amounts(invoice)
        self.items: List[InvoiceItem] = [item for item in invoice.items if item.kind not in rebuilt]
        self.other_currency = currency != invoice.currency_code
        self.converted = False  # whether ``apply`` changed what amounts come to
        billed = billed_records(invoice)
        # Of the records it bills now only expenses need a rate here: hours and costs have lines
        records = [record for record in billed if isinstance(record, Expense)] if records is None else list(records)
        self._records = records
        self.fx = InvoiceFx(currency, day, None, typed)
        # A draft made before there were rates converts from now on, unless a part of it was added as it is
        starts = self.other_currency or renew
        if not starts and in_other_currency([*records, *billed], currency):
            starts = not other_currencies(billed, self.old_currency)
        if invoice.fx_rates is not None or (
            starts and InvoiceFx.decide_conversion([*records, *billed], currency, invoice.project)
        ):
            if renew:
                self.fx.rates = {}
            elif self.other_currency:
                self.fx.rates = self._entered_rate_back(currency, typed)
            else:
                self.fx.rates = self._kept_rates(day, typed)
        self._originals: Dict[int, List[Tuple[Decimal, str]]] = {}
        if self.converts:
            self._originals = self._original_prices()
            self._ensure_rates(records)

    @property
    def converts(self) -> bool:
        """Whether the draft converts amounts; if not, only its currency and date change, as they always did."""
        return self.fx.rates is not None

    @property
    def discount(self) -> Decimal:
        """The discount of the whole invoice given as an amount."""
        return self.fx.convert(self.invoice.discount_amount, self.old_currency)

    def amount(self, item: InvoiceItem) -> Decimal:
        """Net amount of a line after the change."""
        return line_amount(self._changed(item), self.fx.rates)

    def hold(self) -> None:
        """Hold the draft until the transaction ends, or refuse when somebody changed it meanwhile."""
        hold_draft(self.invoice, self._read)

    def apply(self) -> None:
        """Convert the lines and the discount of the draft and keep its new rates. The caller commits."""
        invoice = self.invoice
        prices_change = False
        if self.converts:
            changed = {item: self._changed(item) for item in self.items}
            self.fx.check_amounts(changed.values(), self._records)
            # Only what differs: each value written is a statement and a line in the history of the invoice
            if invoice.discount_amount != self.discount:
                invoice.discount_amount = self.discount
            for item, line in changed.items():
                if line.unit_price != item.unit_price:
                    item.unit_price, prices_change = line.unit_price, True
                if line.discount_amount != (item.discount_amount or 0):
                    item.discount_amount = line.discount_amount
            # A rate that is no longer needed converts nothing
            self.converted = self.other_currency or not self.fx.rates.items() <= (invoice.fx_rates or {}).items()
        invoice.currency_code, invoice.issue_date, invoice.fx_rates = self.fx.currency, self.fx.day, self.fx.rates
        if self.other_currency:
            # The invoice's own goods are in its currency; a project's good keeps the one it has
            InvoiceGoodsService.sync_currency(invoice)
        if prices_change or self.other_currency:
            # Hours lines name their rate with the currency ("- 40.00 EUR/h"): write them again
            InvoiceTimeService().apply_template(invoice, invoice.line_template, keep_edited=True)
        invoice.calculate_totals()

    def _kept_rates(self, day: date, typed: Optional[Dict[str, TypedRate]]) -> Dict[str, Dict]:
        """Rates that stay in the same currency: on the same day those found, and on any day those entered by hand."""
        same_day = day == self.invoice.issue_date
        return {
            code: rate
            for code, rate in (self.invoice.fx_rates or {}).items()
            if (typed is None if rate["set"] else same_day and code not in (typed or {}))
        }

    def _entered_rate_back(self, currency: str, typed: Optional[Dict[str, TypedRate]]) -> Dict[str, Dict]:
        """The rate entered for the draft between its currency and the new one, the other way round."""
        entered = (self.invoice.fx_rates or {}).get(currency)
        if not entered or not entered["set"] or self.old_currency in (typed or {}):
            return {}
        return {self.old_currency: {**entered, "rate": f"{DIGITS.divide(1, Decimal(entered['rate'])):f}"}}

    def _ensure_rates(self, records: List[Any]) -> None:
        """Have the rates the draft needs from now on, and no others."""
        by_hand = [item.unit_price for item in self.items if item.id not in self._originals]
        by_hand += [self.invoice.discount_amount, *(item.discount_amount for item in self.items)]
        needed = {code for amounts in self._originals.values() for _amount, code in amounts}
        needed |= self.fx.currencies(records) | ({self.old_currency} if any(by_hand) else set())
        self.fx.ensure(needed)
        self.fx.rates = {code: rate for code, rate in self.fx.rates.items() if code in needed}

    def _changed(self, item: InvoiceItem) -> InvoiceItem:
        """The line as it is after the change."""
        amounts = self._originals.get(item.id) or [(item.unit_price, self.old_currency)]
        return InvoiceItem(
            item.invoice_id,
            item.description,
            item.quantity,
            sum((self.fx.convert(amount, code) for amount, code in amounts), Decimal("0")),
            discount_percent=item.discount_percent,
            discount_amount=self.fx.convert(item.discount_amount, self.old_currency),
        )

    def _original_prices(self) -> Dict[int, List[Tuple[Decimal, str]]]:
        """What the hours and cost lines come from, in their own currencies.

        A line is left out when its price was edited, or no longer is what its hours or costs come to, for example
        because the rate of the project changed since: another currency must not raise a price unnoticed.
        """
        sources = defaultdict(list)
        links = active_time_links(self.invoice).all()
        table = RateTable(link.time_entry.project_id for link in links)
        for link in links:
            rate = table(link.time_entry)
            source = (rate.rate, self.fx.rate_currency(link.time_entry, rate) if rate.found else self.old_currency)
            if source not in sources[link.invoice_item_id]:
                sources[link.invoice_item_id].append(source)
        for item_id, costs in InvoiceCostsService.costs_by_line(self.invoice).items():
            sources[item_id] = [(cost_amount(cost), cost.currency_code) for cost in costs]
        return {
            item.id: sources[item.id]
            for item in self.items
            if item.id in sources
            and not item.price_edited
            and (item.kind == LINE_KIND_COST or (item.kind == LINE_KIND_TIME and len(sources[item.id]) == 1))
            and self._old_price(sources[item.id]) == item.unit_price
        }

    def _old_price(self, amounts: List[Tuple[Decimal, str]]) -> Optional[Decimal]:
        rates = self.invoice.fx_rates
        if rates is not None and {code for _amount, code in amounts} - {self.old_currency, *rates}:
            return None
        return sum((at_invoice_rate(amount, code, self.old_currency, rates) for amount, code in amounts), Decimal("0"))


def corrected_rates(invoice: Invoice) -> List[Dict[str, Any]]:
    """Rates of a draft that were corrected in Exchange rates since, as they are now, with the text of the one it
    uses in ``kept``. No bank is asked for it."""
    corrected = []
    for code, kept in sorted(used_rates(invoice).items()):
        if kept["set"]:
            continue
        day = invoice.issue_date
        found = CurrencyService.find_rate(code, invoice.currency_code, day, ask_bank=False)
        now = found and rate_entry(code, invoice.currency_code, found.rate, found.published_on or day)
        if now and now["text"] != kept["text"]:
            corrected.append({**now, "kept": kept["text"]})
    return corrected
