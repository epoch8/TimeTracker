"""Admin page for exchange rates: enter and correct them, choose the central bank they are fetched from."""

from typing import Any, Dict, Mapping, Optional

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_babel import gettext as _
from flask_login import login_required

from app.models import Settings
from app.services.currency_service import CurrencyService
from app.utils.datetime_utils import parse_date
from app.utils.db import safe_commit
from app.utils.permissions import admin_or_permission_required

exchange_rates_bp = Blueprint("exchange_rates", __name__)


def _typed(values: Mapping[str, str]) -> Dict[str, str]:
    """Return the rate as typed in the form, or as given in the link that corrects one."""
    typed = {name: values.get(name, "").strip() for name in ("base_code", "quote_code", "date", "rate")}
    typed["base_code"], typed["quote_code"] = typed["base_code"].upper(), typed["quote_code"].upper()
    return typed


def _confirmation(typed: Mapping[str, str]) -> str:
    """Name what the person agrees to save, so that a number typed after the question is asked about again."""
    return "{base_code}/{quote_code}/{date}/{rate}".format(**typed)


def _render(typed: Mapping[str, str], refusal: Optional[Dict[str, Any]] = None):
    settings = Settings.get_settings()
    return render_template(
        "admin/exchange_rates.html",
        typed=typed,
        refusal=refusal,
        confirmation=_confirmation(typed) if refusal and refusal["error"] != "invalid" else None,
        rates=CurrencyService.list_rates(page=request.args.get("page", 1, type=int)),
        bank=settings.exchange_rate_provider,
        bank_currency=settings.exchange_rate_pivot,
        today=CurrencyService.today().isoformat(),
    )


@exchange_rates_bp.route("/admin/exchange-rates")
@login_required
@admin_or_permission_required("manage_settings")
def index():
    """List the exchange rates, with the form to add one or to correct the one given in the address."""
    return _render({**_typed(request.args), "date": request.args.get("date") or CurrencyService.today().isoformat()})


@exchange_rates_bp.route("/admin/exchange-rates", methods=["POST"])
@login_required
@admin_or_permission_required("manage_settings")
def save():
    """Save an entered rate, or fetch it from the bank with the other button of the form.

    A second rate for the day and an unusual one are saved after a confirmation.
    """
    typed = _typed(request.form)
    day = parse_date(typed["date"], "%Y-%m-%d")
    if request.form.get("fetch"):
        return _finish(typed, CurrencyService.look_up(typed["base_code"], typed["quote_code"], day))
    agreed = request.form.get("confirm") == _confirmation(typed)
    result = CurrencyService.save_manual_rate(
        typed["base_code"],
        typed["quote_code"],
        day,
        typed["rate"],
        replace=agreed,
        confirmed=agreed,
    )
    return _finish(typed, result)


def _finish(typed: Mapping[str, str], result: Dict[str, Any]):
    """Commit and go back to the list, or show the form again with what is wrong."""
    if not result["success"]:
        return _render(typed, result), 400 if result["error"] == "invalid" else 409
    if safe_commit("save_exchange_rate"):
        flash(result["message"], "success")
    else:
        flash(_("Could not save the exchange rate"), "error")
    return redirect(url_for("exchange_rates.index"))


@exchange_rates_bp.route("/admin/exchange-rates/bank", methods=["POST"])
@login_required
@admin_or_permission_required("manage_settings")
def choose_bank():
    """Choose the central bank whose rates are fetched, or turn fetching off."""
    result = CurrencyService.choose_bank(request.form.get("bank", ""))
    if result["success"] and not safe_commit("choose_exchange_rate_bank"):
        flash(_("Could not save the bank"), "error")
    else:
        flash(result["message"], "success" if result["success"] else "error")
    return redirect(url_for("exchange_rates.index"))
