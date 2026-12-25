"""Pages of the Prepayments module: money that a client pays in advance, recorded on the page of the client.

And the buttons of an invoice that is paid from it.
"""

from datetime import date
from typing import Any, Callable, Dict, List, Optional, Tuple

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_babel import gettext as _
from flask_login import current_user, login_required

from app import log_event
from app.constants import WebhookEvent
from app.models import Client, Invoice, Prepayment, PrepaymentReceipt
from app.models.prepayment import RECEIPT, REFUND
from app.services import InvoiceService
from app.services.currency_service import CurrencyService
from app.services.invoice_prepayment_service import InvoicePrepaymentService
from app.services.prepayment_service import PrepaymentService, ReceiptData
from app.utils import billing_entities, client_entities
from app.utils.db import safe_commit
from app.utils.invoice_currency import currency_options
from app.utils.invoice_events import emit_invoice_event
from app.utils.module_helpers import is_module_enabled, module_enabled
from app.utils.permissions import admin_or_permission_required
from app.utils.scope_filter import user_can_access_client

prepayments_bp = Blueprint("prepayments", __name__)


def _client_or_abort(client_id: int) -> Client:
    client = Client.query.get_or_404(client_id)
    if not user_can_access_client(current_user, client_id):
        abort(403)
    return client


def _prepayment_or_404(client: Client, prepayment_id: int) -> Prepayment:
    """The prepayment, if it is one of this client that the current user may see."""
    for prepayment in PrepaymentService().visible(client, current_user):
        if prepayment.id == prepayment_id:
            return prepayment
    abort(404)


def _receipt_or_404(prepayment: Prepayment, receipt_id: int) -> PrepaymentReceipt:
    for receipt in prepayment.receipts:
        if receipt.id == receipt_id:
            return receipt
    abort(404)


def _parse_day(value: str) -> Optional[date]:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _posted(saved: Optional[ReceiptData] = None) -> ReceiptData:
    """The values of the form. A legal entity that the form does not offer stays as it is saved."""
    form = request.form
    entities = {
        name: form.get(name, type=int) if name in form or saved is None else getattr(saved, name)
        for name in ("client_entity_id", "billing_entity_id")
    }
    names = ("amount", "original_amount", "original_currency", "rate", "rate_base", "day_rate", "reference", "note")
    texts = {name: form.get(name, "").strip() for name in names}
    if texts["rate_base"] == "original":
        texts["rate_base"] = texts["original_currency"]
    return ReceiptData(received_on=_parse_day(form.get("received_on", "")), **texts, **entities)


def _confirmation(data: ReceiptData) -> str:
    """Name what the person agrees to record twice, so that other values are asked about again."""
    return "/".join(str(value) for value in (data.received_on, data.amount, data.original_amount, data.reference))


def _entity_options(entities: List[Any], label: str, saved: Any) -> List[Tuple[Any, str]]:
    """Options for a legal entity, none when there is nothing to choose from. The saved one may be archived."""
    if saved is not None and saved not in entities:
        entities = entities + [saved]
    return [("", _("Not specified")), *((row.id, getattr(row, label)) for row in entities)] if entities else []


def _render(
    client: Client,
    data: ReceiptData,
    currency: str,
    receipt: Optional[PrepaymentReceipt] = None,
    refusal: Optional[Dict[str, Any]] = None,
    prepayment: Optional[Prepayment] = None,
    **context: Any,
):
    """Show the form, with what was typed and why it is not saved."""
    data = (refusal or {}).get("data", data)
    # Not next to a refusal: that says what is left itself, or that the prepayment is deleted
    says_returnable = context["kind"] == REFUND and not refusal
    payers = client_entities.active_entities(client.id) if client_entities.module_on(current_user) else []
    receivers = billing_entities.active_entities() if billing_entities.module_on(current_user) else []
    page = render_template(
        "prepayments/form.html",
        client=client,
        data=data,
        currency=currency,
        receipt=receipt,
        refusal=refusal,
        confirmation=_confirmation(data) if refusal and refusal["error"] == "duplicate" else None,
        currencies=[("", "-")]
        + [(code, code) for code in currency_options(data.original_currency) if code != currency],
        payers=_entity_options(payers, "label", receipt.client_entity if receipt else None),
        receivers=_entity_options(receivers, "short_name", receipt.billing_entity if receipt else None),
        today=CurrencyService.today().isoformat(),
        prepayment=prepayment,
        returnable=PrepaymentService().returnable(prepayment, receipt) if says_returnable else None,
        **context,
    )
    if not refusal:
        return page
    return page, 400 if refusal["error"] == "invalid" else 409


def _finish(client: Client, result: Dict[str, Any], event: str):
    """Commit and go back to the client."""
    if safe_commit(event.replace(".", "_"), {"client_id": client.id}):
        log_event(event, user_id=current_user.id, client_id=client.id)
        flash(result["message"], "success")
    else:
        flash(_("Could not save the prepayment"), "error")
    return redirect(url_for("clients.view_client", client_id=client.id))


@prepayments_bp.route("/clients/<int:client_id>/prepayments/new", methods=["GET", "POST"])
@login_required
@module_enabled("prepayments")
@admin_or_permission_required("manage_payments")
def new_prepayment(client_id: int):
    """Record the first money for a prepayment. ``target`` in the address says what it is for."""
    client = _client_or_abort(client_id)
    service = PrepaymentService()
    chosen = request.args.get("target")
    target = next((target for target in service.targets(client, current_user) if target.value == chosen), None)
    if target is None:
        abort(404)
    context = {"currency": target.currency, "project": target.project, "kind": RECEIPT}
    if request.method == "GET":
        return _render(client, ReceiptData(received_on=CurrencyService.today()), **context)
    data = _posted()
    result = service.create(client, target, data, current_user.id)
    if not result["success"]:
        return _render(client, data, refusal=result, **context)
    return _finish(client, result, "prepayment.created")


@prepayments_bp.route("/clients/<int:client_id>/prepayments/<int:prepayment_id>/receipts/new", methods=["GET", "POST"])
@login_required
@module_enabled("prepayments")
@admin_or_permission_required("manage_payments")
def new_receipt(client_id: int, prepayment_id: int):
    """Record more money received, or with ``?kind=refund`` money returned to the client."""
    client = _client_or_abort(client_id)
    prepayment = _prepayment_or_404(client, prepayment_id)
    kind = REFUND if request.args.get("kind") == REFUND else RECEIPT
    context = {"currency": prepayment.currency_code, "project": prepayment.project, "kind": kind}
    if request.method == "GET":
        return _render(client, ReceiptData(received_on=CurrencyService.today()), prepayment=prepayment, **context)
    data = _posted()
    confirmed = request.form.get("confirm") == _confirmation(data)
    result = PrepaymentService().add(prepayment, kind, data, current_user.id, confirmed=confirmed)
    if not result["success"]:
        return _render(client, data, refusal=result, prepayment=prepayment, **context)
    return _finish(client, result, "prepayment.receipt_added")


@prepayments_bp.route(
    "/clients/<int:client_id>/prepayments/<int:prepayment_id>/receipts/<int:receipt_id>", methods=["GET", "POST"]
)
@login_required
@module_enabled("prepayments")
@admin_or_permission_required("manage_payments")
def edit_receipt(client_id: int, prepayment_id: int, receipt_id: int):
    """Correct money received or returned."""
    client = _client_or_abort(client_id)
    prepayment = _prepayment_or_404(client, prepayment_id)
    receipt = _receipt_or_404(prepayment, receipt_id)
    context = {"currency": prepayment.currency_code, "project": prepayment.project, "kind": receipt.kind}
    saved = ReceiptData.of(receipt)
    if request.method == "GET":
        return _render(client, saved, prepayment=prepayment, receipt=receipt, **context)
    data = _posted(saved)
    result = PrepaymentService().edit(prepayment, receipt_id, data)
    if not result["success"]:
        return _render(client, data, refusal=result, prepayment=prepayment, receipt=receipt, **context)
    return _finish(client, result, "prepayment.receipt_changed")


@prepayments_bp.route(
    "/clients/<int:client_id>/prepayments/<int:prepayment_id>/receipts/<int:receipt_id>/delete", methods=["POST"]
)
@login_required
@module_enabled("prepayments")
@admin_or_permission_required("manage_payments")
def delete_receipt(client_id: int, prepayment_id: int, receipt_id: int):
    """Delete a record entered by mistake."""
    client = _client_or_abort(client_id)
    prepayment = _prepayment_or_404(client, prepayment_id)
    _receipt_or_404(prepayment, receipt_id)
    result = PrepaymentService().delete(prepayment, receipt_id)
    if not result["success"]:
        flash(result["message"], "error")
        return redirect(url_for("clients.view_client", client_id=client.id))
    return _finish(client, result, "prepayment.receipt_deleted")


def _invoice_or_abort(invoice_id: int) -> Invoice:
    invoice = Invoice.query.get_or_404(invoice_id)
    if not InvoiceService().user_can_access_invoice(invoice, current_user.id, current_user.is_admin):
        abort(403)
    return invoice


def _money_or_abort(invoice_id: int) -> Invoice:
    """The invoice, if the current user may move the money of the prepayment it is paid from or can be paid from."""
    invoice = _invoice_or_abort(invoice_id)
    if not InvoicePrepaymentService().may_move_money(invoice, current_user):
        abort(403)
    return invoice


def _save_on_invoice(invoice: Invoice, result: Dict[str, Any], event: str) -> bool:
    """Commit when something is changed, and say what."""
    if not result["success"]:
        flash(result["message"], "error")
        return False
    if not safe_commit(event.replace(".", "_"), {"invoice_id": invoice.id}):
        flash(_("Could not save the invoice due to a database error."), "error")
        return False
    log_event(event, user_id=current_user.id, invoice_id=invoice.id)
    flash(result["message"], "success")
    return True


def _move_money(invoice_id: int, act: Callable[[Invoice, int], Dict[str, Any]], event: str):
    """Pay the invoice from its prepayment or give the money back, and go back to the invoice."""
    invoice = _money_or_abort(invoice_id)
    before = invoice.status
    if _save_on_invoice(invoice, act(invoice, current_user.id), event):
        emit_invoice_event(
            WebhookEvent.INVOICE_UPDATED.value, invoice, previous_status=before, new_status=invoice.status
        )
    return redirect(url_for("invoices.view_invoice", invoice_id=invoice_id))


@prepayments_bp.route("/invoices/<int:invoice_id>/prepayment", methods=["POST"])
@login_required
@module_enabled("prepayments")
def choose_for_invoice(invoice_id: int):
    """Decide whether a draft is to be paid from the client's prepayment (``use=1``). Who edits it may decide."""
    invoice = _invoice_or_abort(invoice_id)
    result = InvoicePrepaymentService().choose(invoice, use=request.form.get("use") == "1", user=current_user)
    _save_on_invoice(invoice, result, "prepayment.chosen")
    view = "full" if request.form.get("view") == "full" else None  # the page where the button was pressed
    return redirect(url_for("invoices.view_invoice", invoice_id=invoice_id, view=view, _anchor="draftPrepayment"))


@prepayments_bp.route("/invoices/<int:invoice_id>/prepayment/draw", methods=["POST"])
@login_required
@module_enabled("prepayments")
@admin_or_permission_required("manage_payments")
def pay_invoice(invoice_id: int):
    """Pay an issued invoice from the client's prepayment."""
    return _move_money(invoice_id, InvoicePrepaymentService().pay, "prepayment.drawn")


@prepayments_bp.route("/invoices/<int:invoice_id>/prepayment/return", methods=["POST"])
@login_required
@module_enabled("prepayments")
@admin_or_permission_required("manage_payments")
def return_from_invoice(invoice_id: int):
    """Give the money of an issued invoice back to the prepayment."""
    return _move_money(invoice_id, InvoicePrepaymentService().give_back, "prepayment.returned")


@prepayments_bp.app_template_global()
def prepayments_card(client: Client) -> Optional[Dict[str, Any]]:
    """What the Prepayment card of the client page shows; None with the module off or without the permission."""
    if not is_module_enabled("prepayments"):
        return None
    if not current_user.is_admin and not current_user.has_permission("manage_payments"):
        return None
    return PrepaymentService().overview(client, current_user)
