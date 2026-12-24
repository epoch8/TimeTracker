"""What the documents of an invoice say about the prepayment that the invoice is paid from.

When the invoice is issued, three amounts are fixed on it: what was taken from the prepayment, what the client still
had to pay, and what was left of the prepayment. The PDF prints these amounts and not those of today, so a PDF made
again later is the one that the client already has.
"""

import logging
from decimal import Decimal
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from flask_babel import gettext as _

from app.utils.pdf_template_schema import get_page_dimensions_points

logger = logging.getLogger(__name__)

ZERO = Decimal("0.00")
PAGE_EDGE = 20  # points of an own layout that stay empty next to the edge of the page


class PrepaymentAmounts(NamedTuple):
    """Amounts for the template of a document. Without a prepayment the total is due and the others are zero."""

    already_paid: Decimal
    prepayment_drawn: Decimal
    amount_due: Decimal
    prepayment_left: Decimal

    def rows(self) -> List[Tuple[str, Decimal]]:
        """Labels and amounts to print under the total; none without a prepayment."""
        if not self.prepayment_drawn:
            return []
        rows = [
            (_("Paid from prepayment"), self.prepayment_drawn),
            (_("Amount due"), self.amount_due),
            (_("Prepayment left after this invoice"), self.prepayment_left),
        ]
        return [(_("Already paid or credited"), self.already_paid), *rows] if self.already_paid else rows


def prepayment_amounts(invoice: Any, total: Decimal) -> PrepaymentAmounts:
    """The amounts fixed on the invoice when it was issued, for its PDF."""
    drawn = getattr(invoice, "prepayment_drawn", None)
    if not isinstance(drawn, Decimal) or not drawn:
        return PrepaymentAmounts(ZERO, ZERO, total, ZERO)
    due = invoice.prepayment_amount_due
    return PrepaymentAmounts(max(ZERO, total - drawn - due), drawn, due, invoice.prepayment_balance_after)


def prepayment_amounts_today(invoice: Any) -> PrepaymentAmounts:
    """The same for an email, which asks for what is still to pay: with what was paid since and a late fee."""
    amounts = prepayment_amounts(invoice, invoice.total_amount)
    if not amounts.prepayment_drawn:
        return amounts
    paid = invoice.amount_paid + invoice.issued_credits_total - amounts.prepayment_drawn
    return amounts._replace(already_paid=max(ZERO, paid), amount_due=max(ZERO, invoice.outstanding_amount))


def _number(element: Dict[str, Any], key: str) -> float:
    """Position or size of an element; the layout editor saves some of them as text."""
    try:
        return float(element.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _layout_text(layout: Dict[str, Any]) -> str:
    return " ".join(str(element.get("text") or "") for element in layout.get("elements", []))


def add_lines_under_total(layout: Dict[str, Any], lines: List[str], page_size: str) -> Optional[Dict[str, Any]]:
    """A visual layout with ``lines`` under its total, and what is below the total moved down.

    None when the layout has no total or no room for the lines. An element that would leave the page stays in place.
    """
    from reportlab.pdfbase.pdfmetrics import stringWidth

    from app.utils.pdf_fonts import resolve_font

    elements = layout.get("elements", [])
    totals = [e for e in elements if "invoice.total_amount" in str(e.get("text") or "") and not e.get("hidden")]
    if not totals:
        return None
    page = get_page_dimensions_points(page_size)
    total = max(totals, key=lambda element: _number(element, "y"))
    style = total.get("style") or {}
    size = _number(style, "size") or 10
    top = _number(total, "y") + size * 1.6
    height = size * (1.2 * len(lines) + 0.8)
    if top + height > page["height"] - PAGE_EDGE:
        return None

    x = _number(total, "x")
    if style.get("align") != "right":  # the lines are longer than the total and grow to the right
        widest = max(stringWidth(line, resolve_font(style.get("font", "Helvetica")), size) for line in lines)
        x = min(x, page["width"] - PAGE_EDGE - widest)
        style = {**style, "align": "left"}

    def moved(element: Dict[str, Any]) -> Dict[str, Any]:
        y = _number(element, "y")
        fits = y + _number(element, "height") + height <= page["height"] - PAGE_EDGE
        return {**element, "y": y + height} if y > _number(total, "y") + size / 2 and fits else element

    added = {**total, "x": x, "y": top, "height": 0, "text": "\n".join(lines), "style": style}
    return {**layout, "elements": [*map(moved, elements), added]}


def layout_with_prepayment(layout: Dict[str, Any], lines: List[str], page_size: str) -> Dict[str, Any]:
    """The visual layout to print an invoice with: a layout that prints ``amount_due`` itself stays as it is."""
    if not lines or "amount_due" in _layout_text(layout):
        return layout
    changed = add_lines_under_total(layout, lines, page_size)
    if changed is None:
        logger.warning("The visual invoice layout for %s has no place for what a prepayment paid", page_size)
    return changed or layout


def template_hides_prepayment(invoice: Any) -> bool:
    """Whether the PDF of the invoice would show only its total although a part is paid from a prepayment.

    True for an own HTML template that does not use ``amount_due``, and for a visual layout without a place for it.
    """
    from app.models import InvoicePDFTemplate
    from app.utils.invoice_templates import resolve_invoice_template

    template = resolve_invoice_template(invoice)
    if not template.is_visual:
        return "amount_due" not in (template.html or "")
    saved = InvoicePDFTemplate.query.filter_by(page_size="A4").first()
    layout = saved.get_template_json() if saved else None
    if not layout:  # printed with the default layout
        return False
    return "amount_due" not in _layout_text(layout) and add_lines_under_total(layout, ["0"] * 4, "A4") is None
