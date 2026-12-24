from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_babel import gettext as _
from flask_babel import ngettext
from flask_login import current_user, login_required
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import joinedload

from app import db, log_event, track_event
from app.models import Client, Invoice, Payment, User
from app.services.invoice_prepayment_service import InvoicePrepaymentService
from app.services.payment_service import (
    NOT_RECEIVED_STATUSES,
    PaymentChange,
    PaymentService,
    lock_invoice,
    lock_payment,
    payment_amount_error,
    payment_currency,
    payment_currency_error,
    payment_update_error,
    prepayment_draw_error,
)
from app.utils.db import safe_commit
from app.utils.excel_export import create_payments_list_excel
from app.utils.invoice_currency import currency_totals_json, single_currency_totals, sum_by_currency, sum_in_currency
from app.utils.module_helpers import module_enabled

payments_bp = Blueprint("payments", __name__)


def _flash_payment_change(change: PaymentChange) -> bool:
    """Show what the changed payment did to its invoice. False: nothing was saved, and the message says why."""
    if change.error:
        flash(change.error["message"], "error")
        return False
    if change.warnings:
        flash(_("Payment saved, but inventory could not be updated. Please verify stock levels."), "warning")
    return True


def _flash_bulk_result(result: Dict[str, Any]) -> None:
    """Say why some of the payments changed in bulk stayed as they were."""
    for message in result["errors"]:
        flash(message, "error")
    if result["warnings"]:
        flash(_("Payment saved, but inventory could not be updated. Please verify stock levels."), "warning")
    if result["no_permission"]:
        flash(
            ngettext(
                "Skipped %(num)d payment (no permission)",
                "Skipped %(num)d payments (no permission)",
                result["no_permission"],
            ),
            "warning",
        )
    if result["other_currency"]:
        flash(
            ngettext(
                "Skipped %(num)d payment: not in the currency of the invoice",
                "Skipped %(num)d payments: not in the currency of the invoice",
                result["other_currency"],
            ),
            "warning",
        )
    if result["from_prepayment"]:
        flash(
            ngettext(
                "Skipped %(num)d payment made from a prepayment",
                "Skipped %(num)d payments made from a prepayment",
                result["from_prepayment"],
            ),
            "warning",
        )
    if result["failed"]:
        flash(
            ngettext(
                "%(num)d payment could not be changed. Please check server logs.",
                "%(num)d payments could not be changed. Please check server logs.",
                result["failed"],
            ),
            "error",
        )


@payments_bp.route("/payments")
@login_required
@module_enabled("payments")
def list_payments():
    """List all payments"""
    # Get filter parameters
    status_filter = request.args.get("status", "")
    method_filter = request.args.get("method", "")
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")
    invoice_id = request.args.get("invoice_id", type=int)

    # Base query
    query = Payment.query

    # Apply filters based on user role
    if not current_user.is_admin:
        # Regular users can only see payments for their own invoices
        query = query.join(Invoice).filter(Invoice.created_by == current_user.id)

    # Apply status filter
    if status_filter:
        query = query.filter(Payment.status == status_filter)

    # Apply payment method filter
    if method_filter:
        query = query.filter(Payment.method == method_filter)

    # Apply date range filter
    if date_from:
        try:
            date_from_obj = datetime.strptime(date_from, "%Y-%m-%d").date()
            query = query.filter(Payment.payment_date >= date_from_obj)
        except ValueError:
            flash(_("Invalid from date format"), "error")

    if date_to:
        try:
            date_to_obj = datetime.strptime(date_to, "%Y-%m-%d").date()
            query = query.filter(Payment.payment_date <= date_to_obj)
        except ValueError:
            flash(_("Invalid to date format"), "error")

    # Apply invoice filter
    if invoice_id:
        query = query.filter(Payment.invoice_id == invoice_id)

    # Get payments
    query = query.options(joinedload(Payment.invoice))
    payments = query.order_by(Payment.payment_date.desc(), Payment.created_at.desc()).all()

    # Calculate summary statistics. A payment from a prepayment is in the list, but that money came in earlier
    received = [payment for payment in payments if not payment.is_prepayment_draw]
    total_payments = len(received)

    # Status breakdown
    completed_payments = [p for p in received if p.status == "completed"]
    pending_payments = [p for p in received if p.status == "pending"]
    failed_payments = [p for p in received if p.status == "failed"]
    refunded_payments = [p for p in received if p.status == "refunded"]

    amounts = {
        "total_amount": lambda p: p.amount,
        "total_fees": lambda p: p.gateway_fee,
        "total_net": lambda p: p.net_amount or p.amount,
        "completed_amount": lambda p: p.amount if p.status == "completed" else 0,
        "pending_amount": lambda p: p.amount if p.status == "pending" else 0,
        "refunded_amount": lambda p: p.amount if p.status == "refunded" else 0,
    }
    by_currency = sum_by_currency(received, amounts)
    summary = {
        "total_payments": total_payments,
        "completed_count": len(completed_payments),
        "pending_count": len(pending_payments),
        "failed_count": len(failed_payments),
        "refunded_count": len(refunded_payments),
        "by_currency": by_currency,
        "total": sum_in_currency(received, amounts, lambda p: p.payment_date, request.args.get("currency")),
        # One number each only while all amounts are in one currency, else None
        **{
            name: None if amount is None else float(amount)
            for name, amount in single_currency_totals(by_currency, amounts).items()
        },
    }

    # Get unique payment methods for filter dropdown
    payment_methods = db.session.query(Payment.method).distinct().filter(Payment.method.isnot(None)).all()
    payment_methods = [method[0] for method in payment_methods]

    # Track event
    track_event(
        current_user.id,
        "payments_viewed",
        properties={
            "total_payments": total_payments,
            "filters_applied": bool(status_filter or method_filter or date_from or date_to or invoice_id),
        },
    )

    return render_template(
        "payments/list.html",
        payments=payments,
        summary=summary,
        payment_methods=payment_methods,
        filters={
            "status": status_filter,
            "method": method_filter,
            "date_from": date_from,
            "date_to": date_to,
            "invoice_id": invoice_id,
        },
    )


@payments_bp.route("/payments/<int:payment_id>")
@login_required
@module_enabled("payments")
def view_payment(payment_id):
    """View payment details"""
    payment = Payment.query.get_or_404(payment_id)

    # Check access permissions
    if not current_user.is_admin and payment.invoice.created_by != current_user.id:
        flash(_("You do not have permission to view this payment"), "error")
        return redirect(url_for("payments.list_payments"))

    return render_template("payments/view.html", payment=payment)


@payments_bp.route("/payments/create", methods=["GET", "POST"])
@login_required
@module_enabled("payments")
def create_payment():
    """Create a new payment"""
    if request.method == "POST":
        # Get form data
        invoice_id = request.form.get("invoice_id", type=int)
        amount_str = request.form.get("amount", "0").strip()
        currency = request.form.get("currency", "").strip().upper()
        payment_date_str = request.form.get("payment_date", "").strip()
        method = request.form.get("method", "").strip()
        reference = request.form.get("reference", "").strip()
        notes = request.form.get("notes", "").strip()
        status = request.form.get("status", "completed").strip()
        gateway_transaction_id = request.form.get("gateway_transaction_id", "").strip()
        gateway_fee_str = request.form.get("gateway_fee", "0").strip()

        # Validate required fields
        if not invoice_id or not amount_str or not payment_date_str:
            flash(_("Invoice, amount, and payment date are required"), "error")
            invoices = get_user_invoices()
            return render_template("payments/create.html", invoices=invoices)

        # Get invoice
        invoice = Invoice.query.get(invoice_id)
        if not invoice:
            flash(_("Selected invoice not found"), "error")
            invoices = get_user_invoices()
            return render_template("payments/create.html", invoices=invoices)

        # Check access permissions
        if not current_user.is_admin and invoice.created_by != current_user.id:
            flash(_("You do not have permission to add payments to this invoice"), "error")
            return redirect(url_for("payments.list_payments"))

        lock_invoice(invoice)
        # A cancelled invoice has let go of its hours; a payment must not bring it back as paid
        if invoice.status == "cancelled":
            flash(
                _(
                    "Invoice %(number)s is cancelled; payments cannot be recorded on it",
                    number=invoice.invoice_number,
                ),
                "error",
            )
            invoices = get_user_invoices()
            return render_template("payments/create.html", invoices=invoices)

        # Validate and parse amount
        try:
            amount = Decimal(amount_str)
            amount_error = payment_amount_error(amount)
            if amount_error:
                flash(amount_error, "error")
                invoices = get_user_invoices()
                return render_template("payments/create.html", invoices=invoices)
        except (ValueError, InvalidOperation):
            flash(_("Invalid payment amount"), "error")
            invoices = get_user_invoices()
            return render_template("payments/create.html", invoices=invoices)

        # Validate and parse payment date
        try:
            payment_date = datetime.strptime(payment_date_str, "%Y-%m-%d").date()
        except ValueError:
            flash(_("Invalid payment date format"), "error")
            invoices = get_user_invoices()
            return render_template("payments/create.html", invoices=invoices)

        # Parse gateway fee if provided
        gateway_fee = None
        if gateway_fee_str:
            try:
                gateway_fee = Decimal(gateway_fee_str)
                if gateway_fee < 0:
                    flash(_("Gateway fee cannot be negative"), "error")
                    invoices = get_user_invoices()
                    return render_template("payments/create.html", invoices=invoices)
            except (ValueError, InvalidOperation):
                flash(_("Invalid gateway fee amount"), "error")
                invoices = get_user_invoices()
                return render_template("payments/create.html", invoices=invoices)

        currency_error = payment_currency_error(invoice, currency)
        if currency_error and status not in NOT_RECEIVED_STATUSES:
            flash(currency_error, "error")
            invoices = get_user_invoices()
            return render_template("payments/create.html", invoices=invoices, selected_invoice=invoice), 409

        prepayments, extra = InvoicePrepaymentService(), Decimal("0")
        if request.form.get("extra_to_prepayment") and status == "completed":
            amount, extra = prepayments.split_payment(invoice, amount)
            if not amount:
                flash(_("This invoice is already paid. If it is other money, record it on the client page."), "error")
                invoices = get_user_invoices()
                return render_template("payments/create.html", invoices=invoices, selected_invoice=invoice), 409

        # Create payment
        payment = Payment(
            invoice_id=invoice_id,
            amount=amount,
            currency=currency if currency else invoice.currency_code,
            payment_date=payment_date,
            method=method if method else None,
            reference=reference if reference else None,
            notes=notes if notes else None,
            status=status,
            received_by=current_user.id,
            gateway_transaction_id=gateway_transaction_id if gateway_transaction_id else None,
            gateway_fee=gateway_fee,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )

        # Calculate net amount
        payment.calculate_net_amount()

        rows = PaymentService().payment_rows(invoice)
        outstanding = invoice.outstanding_amount
        db.session.add(payment)
        change = PaymentService().apply_payment_change(invoice, rows_before=rows, actor_id=current_user.id)
        if not _flash_payment_change(change):
            invoices = get_user_invoices()
            return render_template("payments/create.html", invoices=invoices), 409
        if extra:
            recorded = prepayments.record_extra(invoice, amount, extra, payment_date, current_user)
            if not recorded["success"]:
                db.session.rollback()
                flash(recorded["message"], "error")
                invoices, code = get_user_invoices(), 403 if recorded["error"] == "forbidden" else 409
                return render_template("payments/create.html", invoices=invoices, selected_invoice=invoice), code

        # Warn (but allow) when payment exceeds outstanding balance
        if status == "completed" and invoice.payment_status == "overpaid" and amount > outstanding:
            flash(
                _(
                    "Payment exceeds the outstanding amount of %(outstanding)s. Invoice will be marked overpaid.",
                    outstanding=outstanding,
                ),
                "warning",
            )

        if not safe_commit("create_payment", {"invoice_id": invoice_id, "amount": float(amount)}):
            flash(_("Could not create payment due to a database error. Please check server logs."), "error")
            invoices = get_user_invoices()
            return render_template("payments/create.html", invoices=invoices)

        # Track event
        track_event(
            current_user.id,
            "payment_created",
            properties={
                "payment_id": payment.id,
                "invoice_id": invoice_id,
                "amount": float(amount),
                "method": method,
                "status": status,
            },
        )

        flash(f"Payment of {amount} {currency or invoice.currency_code} recorded successfully", "success")
        if extra:
            flash(recorded["message"], "success")
        return redirect(url_for("payments.view_payment", payment_id=payment.id))

    # GET request - show form
    invoices = get_user_invoices()

    # Pre-select invoice if provided in query params
    selected_invoice_id = request.args.get("invoice_id", type=int)
    selected_invoice = None
    if selected_invoice_id:
        selected_invoice = Invoice.query.get(selected_invoice_id)
        if selected_invoice and (current_user.is_admin or selected_invoice.created_by == current_user.id):
            pass
        else:
            selected_invoice = None

    today = date.today().strftime("%Y-%m-%d")

    return render_template("payments/create.html", invoices=invoices, selected_invoice=selected_invoice, today=today)


@payments_bp.route("/payments/<int:payment_id>/edit", methods=["GET", "POST"])
@login_required
@module_enabled("payments")
def edit_payment(payment_id):
    """Edit payment"""
    payment = Payment.query.get_or_404(payment_id)

    # Check access permissions
    if not current_user.is_admin and payment.invoice.created_by != current_user.id:
        flash(_("You do not have permission to edit this payment"), "error")
        return redirect(url_for("payments.list_payments"))
    draw_error = prepayment_draw_error(payment)
    if draw_error:
        flash(draw_error, "error")
        return redirect(url_for("payments.view_payment", payment_id=payment_id))

    if request.method == "POST":
        invoice = payment.invoice
        lock_payment(payment)

        # Get form data
        amount_str = request.form.get("amount", "0").strip()
        # A form without a currency keeps the payment's own: 1,000 GEL must not become 1,000 EUR
        currency = request.form.get("currency", "").strip().upper() or payment.currency
        payment_date_str = request.form.get("payment_date", "").strip()
        method = request.form.get("method", "").strip()
        reference = request.form.get("reference", "").strip()
        notes = request.form.get("notes", "").strip()
        status = request.form.get("status", "completed").strip()
        gateway_transaction_id = request.form.get("gateway_transaction_id", "").strip()
        gateway_fee_str = request.form.get("gateway_fee", "0").strip()

        # Validate and parse amount
        try:
            amount = Decimal(amount_str)
            amount_error = payment_amount_error(amount)
            if amount_error:
                flash(amount_error, "error")
                return render_template("payments/edit.html", payment=payment)
        except (ValueError, InvalidOperation):
            flash(_("Invalid payment amount"), "error")
            return render_template("payments/edit.html", payment=payment)

        # Validate and parse payment date
        try:
            payment_date = datetime.strptime(payment_date_str, "%Y-%m-%d").date()
        except ValueError:
            flash(_("Invalid payment date format"), "error")
            return render_template("payments/edit.html", payment=payment)

        # Parse gateway fee if provided
        gateway_fee = None
        if gateway_fee_str:
            try:
                gateway_fee = Decimal(gateway_fee_str)
                if gateway_fee < 0:
                    flash(_("Gateway fee cannot be negative"), "error")
                    return render_template("payments/edit.html", payment=payment)
            except (ValueError, InvalidOperation):
                flash(_("Invalid gateway fee amount"), "error")
                return render_template("payments/edit.html", payment=payment)

        currency_error = payment_update_error(payment, amount, currency, status)
        if currency_error:
            flash(currency_error, "error")
            return render_template("payments/edit.html", payment=payment), 409

        rows = PaymentService().payment_rows(invoice)

        # Update payment
        payment.amount = amount
        payment.currency = currency if currency else invoice.currency_code
        payment.payment_date = payment_date
        payment.method = method if method else None
        payment.reference = reference if reference else None
        payment.notes = notes if notes else None
        payment.status = status
        payment.gateway_transaction_id = gateway_transaction_id if gateway_transaction_id else None
        payment.gateway_fee = gateway_fee
        payment.updated_at = datetime.utcnow()

        # Calculate net amount
        payment.calculate_net_amount()

        change = PaymentService().apply_payment_change(invoice, rows_before=rows, actor_id=current_user.id)
        if not _flash_payment_change(change):
            return redirect(url_for("payments.view_payment", payment_id=payment_id))

        if not safe_commit("edit_payment", {"payment_id": payment_id}):
            flash(_("Could not update payment due to a database error. Please check server logs."), "error")
            return render_template("payments/edit.html", payment=payment)

        # Track event
        track_event(
            current_user.id,
            "payment_updated",
            properties={"payment_id": payment.id, "amount": float(amount), "status": status},
        )

        flash(_("Payment updated successfully"), "success")
        return redirect(url_for("payments.view_payment", payment_id=payment.id))

    # GET request - show edit form
    return render_template("payments/edit.html", payment=payment)


@payments_bp.route("/payments/<int:payment_id>/delete", methods=["POST"])
@login_required
@module_enabled("payments")
def delete_payment(payment_id):
    """Delete payment"""
    payment = Payment.query.get_or_404(payment_id)

    # Check access permissions
    if not current_user.is_admin and payment.invoice.created_by != current_user.id:
        flash(_("You do not have permission to delete this payment"), "error")
        return redirect(url_for("payments.list_payments"))

    invoice_id = payment.invoice_id
    result = PaymentService().delete_payment(payment_id, current_user.id)
    if result.get("error") == "database_error":
        flash(_("Could not delete payment due to a database error. Please check server logs."), "error")
        return redirect(url_for("payments.view_payment", payment_id=payment_id))
    if not result["success"]:
        flash(result["message"], "error")
        return redirect(url_for("payments.view_payment", payment_id=payment_id))

    # Track event
    track_event(current_user.id, "payment_deleted", properties={"payment_id": payment_id, "invoice_id": invoice_id})

    flash(_("Payment deleted successfully"), "success")
    return redirect(url_for("invoices.view_invoice", invoice_id=invoice_id))


@payments_bp.route("/payments/bulk-delete", methods=["POST"])
@login_required
@module_enabled("payments")
def bulk_delete_payments():
    """Delete multiple payments at once"""
    payment_ids = request.form.getlist("payment_ids[]", type=int)

    if not payment_ids:
        flash(_("No payments selected for deletion"), "warning")
        return redirect(url_for("payments.list_payments"))

    result = PaymentService().change_in_bulk(payment_ids, current_user.id, current_user.is_admin)
    if not result["success"]:
        flash(_("Could not delete payments due to a database error. Please check server logs."), "error")
        return redirect(url_for("payments.list_payments"))

    deleted_count = result["changed"]
    if deleted_count > 0:
        flash(f'Successfully deleted {deleted_count} payment{"s" if deleted_count != 1 else ""}', "success")
    _flash_bulk_result(result)

    return redirect(url_for("payments.list_payments"))


@payments_bp.route("/payments/bulk-status", methods=["POST"])
@login_required
@module_enabled("payments")
def bulk_update_status():
    """Update status for multiple payments at once"""
    payment_ids = request.form.getlist("payment_ids[]", type=int)
    new_status = request.form.get("status", "").strip()

    if not payment_ids:
        flash(_("No payments selected"), "warning")
        return redirect(url_for("payments.list_payments"))

    # Validate status
    valid_statuses = ["completed", "pending", "failed", "refunded"]
    if not new_status or new_status not in valid_statuses:
        flash(_("Invalid status value"), "error")
        return redirect(url_for("payments.list_payments"))

    result = PaymentService().change_in_bulk(payment_ids, current_user.id, current_user.is_admin, new_status)
    if not result["success"]:
        flash(_("Could not update payments due to a database error"), "error")
        return redirect(url_for("payments.list_payments"))

    updated_count = result["changed"]
    if updated_count > 0:
        flash(
            f'Successfully updated {updated_count} payment{"s" if updated_count != 1 else ""} to {new_status}',
            "success",
        )
    _flash_bulk_result(result)

    return redirect(url_for("payments.list_payments"))


@payments_bp.route("/api/payments/stats")
@login_required
@module_enabled("payments")
def payment_stats():
    """Get payment statistics"""
    # Base query based on user role
    query = Payment.query
    if not current_user.is_admin:
        query = query.join(Invoice).filter(Invoice.created_by == current_user.id)

    # Get date range from request
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")

    if date_from:
        try:
            date_from_obj = datetime.strptime(date_from, "%Y-%m-%d").date()
            query = query.filter(Payment.payment_date >= date_from_obj)
        except ValueError:
            pass

    if date_to:
        try:
            date_to_obj = datetime.strptime(date_to, "%Y-%m-%d").date()
            query = query.filter(Payment.payment_date <= date_to_obj)
        except ValueError:
            pass

    payments = query.filter(Payment.client_money()).options(joinedload(Payment.invoice)).all()

    # Calculate statistics
    amounts = {
        "total_amount": lambda p: p.amount,
        "total_fees": lambda p: p.gateway_fee,
        "total_net": lambda p: p.net_amount or p.amount,
    }
    stats = {
        "total_payments": len(payments),
        **currency_totals_json(sum_by_currency(payments, amounts), amounts),
    }

    # Group by payment method, status and month
    groupings = {
        "by_method": lambda p: p.method or "Unknown",
        "by_status": lambda p: p.status,
        "by_month": lambda p: p.payment_date.strftime("%Y-%m"),
    }
    amount = {"amount": lambda p: p.amount}
    for name, group_of in groupings.items():
        groups = {}
        for payment in payments:
            groups.setdefault(group_of(payment), []).append(payment)
        stats[name] = {
            key: {"count": len(group), **currency_totals_json(sum_by_currency(group, amount), amount)}
            for key, group in groups.items()
        }

    return jsonify(stats)


@payments_bp.route("/payments/export/excel")
@login_required
@module_enabled("payments")
def export_payments_excel():
    """Export payments list as Excel file"""
    # Get filter parameters
    status_filter = request.args.get("status", "")
    method_filter = request.args.get("method", "")
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")
    invoice_id = request.args.get("invoice_id", type=int)

    # Base query
    query = Payment.query

    # Apply filters based on user role
    if not current_user.is_admin:
        # Regular users can only see payments for their own invoices
        query = query.join(Invoice).filter(Invoice.created_by == current_user.id)

    # Apply additional filters
    if status_filter:
        query = query.filter(Payment.status == status_filter)

    if method_filter:
        query = query.filter(Payment.method == method_filter)

    if date_from:
        try:
            date_from_obj = datetime.strptime(date_from, "%Y-%m-%d").date()
            query = query.filter(Payment.payment_date >= date_from_obj)
        except ValueError:
            pass

    if date_to:
        try:
            date_to_obj = datetime.strptime(date_to, "%Y-%m-%d").date()
            query = query.filter(Payment.payment_date <= date_to_obj)
        except ValueError:
            pass

    if invoice_id:
        query = query.filter(Payment.invoice_id == invoice_id)

    # Get payments
    payments = query.order_by(Payment.payment_date.desc()).all()

    # Create Excel file
    output, filename = create_payments_list_excel(payments, request.args.get("currency"))

    # Track Excel export event
    log_event("export.excel", user_id=current_user.id, export_type="payments_list", num_rows=len(payments))
    track_event(current_user.id, "export.excel", {"export_type": "payments_list", "num_rows": len(payments)})

    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=filename,
    )


@payments_bp.route("/payments/<int:payment_id>/refund", methods=["POST"])
@login_required
@module_enabled("payments")
def refund_payment(payment_id):
    """Refund a payment (gateway + local ledger)"""
    payment = Payment.query.get_or_404(payment_id)

    if not current_user.is_admin and payment.invoice.created_by != current_user.id:
        flash(_("You do not have permission to refund this payment"), "error")
        return redirect(url_for("payments.list_payments"))

    if payment.status == "refunded":
        flash(_("This payment has already been refunded"), "warning")
        return redirect(url_for("payments.view_payment", payment_id=payment_id))

    if payment.status != "completed":
        flash(_("Only completed payments can be refunded"), "error")
        return redirect(url_for("payments.view_payment", payment_id=payment_id))

    reason = request.form.get("reason", "").strip() or None

    # Try gateway refund if we have a transaction id
    if payment.gateway_transaction_id:
        from app.payments.registry import get_provider
        from app.services.payment_gateway_service import PaymentGatewayService

        gateway_service = PaymentGatewayService()
        gateway = gateway_service.get_active_gateway(provider=payment.method)
        refund_error = PaymentService.gateway_refund_error(payment) if gateway else None
        if refund_error:
            flash(refund_error, "error")
            return redirect(url_for("payments.view_payment", payment_id=payment_id))
        if gateway:
            try:
                provider_impl = get_provider(gateway)
                result = provider_impl.refund(
                    gateway_transaction_id=payment.gateway_transaction_id,
                    amount=payment.amount,
                    currency=payment_currency(payment.currency, payment.invoice),
                    reason=reason,
                )
                if not result.get("success"):
                    flash(
                        _("Gateway refund failed: %(msg)s", msg=result.get("message", "unknown error")),
                        "error",
                    )
                    return redirect(url_for("payments.view_payment", payment_id=payment_id))
            except Exception as exc:
                current_app.logger.error("Gateway refund error for payment %s: %s", payment_id, exc, exc_info=True)
                flash(_("Gateway refund error: %(msg)s", msg=str(exc)), "error")
                return redirect(url_for("payments.view_payment", payment_id=payment_id))

    # Mark payment as refunded via PaymentService to keep ledger correct
    update_result = PaymentService().update_payment(payment_id, current_user.id, status="refunded")
    if not update_result.get("success"):
        flash(_("Could not update payment status: %(msg)s", msg=update_result.get("message", "")), "error")
        return redirect(url_for("payments.view_payment", payment_id=payment_id))

    flash(_("Payment refunded successfully"), "success")
    return redirect(url_for("payments.view_payment", payment_id=payment_id))


def get_user_invoices():
    """Get invoices accessible by current user"""
    if current_user.is_admin:
        return Invoice.query.filter(Invoice.status != "cancelled").order_by(Invoice.invoice_number.desc()).all()
    else:
        return (
            Invoice.query.filter(Invoice.created_by == current_user.id, Invoice.status != "cancelled")
            .order_by(Invoice.invoice_number.desc())
            .all()
        )
