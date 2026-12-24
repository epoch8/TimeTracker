"""Choosing an invoice's currency in step 1.

Step 1 offers a Currency select. It defaults to the currency of the client's latest invoice,
else Settings.currency. A draft invoice can change its currency in step 1; a sent or paid one
cannot.
"""

import re
from datetime import date
from decimal import Decimal

import pytest
from factories import ApiTokenFactory, ExpenseFactory

from app import db
from app.models import ProjectCost, Settings

pytestmark = [pytest.mark.integration]


def _create_form(project, test_client, **extra):
    """Step 1 of a new invoice for the project, this month, without hours."""
    from datetime import date, timedelta

    data = {
        "client_id": test_client.id,
        "period": "this_month",
        "project_ids": [project.id],
        "projects_touched": "1",
        "hours_layout": "none",
        "due_date": (date.today() + timedelta(days=30)).strftime("%Y-%m-%d"),
        "tax_rate": "0",
    }
    data.update(extra)
    return data


def _usd_settings():
    settings = Settings.get_settings()
    settings.currency = "USD"
    db.session.commit()


def _newest_invoice():
    from app.models import Invoice

    return Invoice.query.order_by(Invoice.id.desc()).first()


def test_create_form_offers_currency_select(app, authenticated_client, project):
    _usd_settings()
    resp = authenticated_client.get(f"/invoices/new?project_id={project.id}")
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert 'name="currency_code"' in html
    assert '<option value="USD" selected>' in html  # the client's default currency


def test_create_uses_chosen_currency(app, authenticated_client, project, test_client):
    _usd_settings()
    resp = authenticated_client.post("/invoices/new", data=_create_form(project, test_client, currency_code="eur"))
    assert resp.status_code in (200, 302)
    assert _newest_invoice().currency_code == "EUR"


def test_create_defaults_to_clients_latest_invoice_currency(app, authenticated_client, project, test_client, invoice):
    _usd_settings()
    invoice.currency_code = "RUB"
    db.session.commit()
    authenticated_client.post("/invoices/new", data=_create_form(project, test_client))
    newest = _newest_invoice()
    assert newest.id != invoice.id
    assert newest.currency_code == "RUB"


def test_create_without_history_uses_settings_currency(app, authenticated_client, project, test_client):
    _usd_settings()
    authenticated_client.post("/invoices/new", data=_create_form(project, test_client, currency_code="bad!"))
    assert _newest_invoice().currency_code == "USD"


def test_edit_draft_changes_currency(app, authenticated_client, invoice):
    _usd_settings()
    resp = authenticated_client.get(f"/invoices/{invoice.id}/step-1")
    assert 'name="currency_code"' in resp.get_data(as_text=True)
    resp = authenticated_client.post(
        f"/invoices/{invoice.id}/step-1",
        data={
            "period": "this_month",
            "project_ids": [invoice.project_id],
            "hours_layout": "none",
            "due_date": invoice.due_date.strftime("%Y-%m-%d"),
            "tax_rate": "0",
            "currency_code": "GEL",
        },
    )
    assert resp.status_code == 302, resp.get_data(as_text=True)[:2000]
    db.session.refresh(invoice)
    assert invoice.currency_code == "GEL"


def test_completed_payment_holds_the_currency_of_a_draft(app, authenticated_client, invoice, user):
    """500 EUR received must not turn into 500 GEL. When it is not counted, the change warns about the prices"""
    from app.models import InvoiceItem
    from app.services import PaymentService

    invoice.currency_code = "EUR"
    db.session.add(InvoiceItem(invoice.id, "Consulting", Decimal("10"), Decimal("100.00")))
    db.session.flush()
    invoice.calculate_totals()
    db.session.commit()
    _token, plain = ApiTokenFactory.create(user.id, scopes="write:invoices")
    api = {"headers": {"Authorization": f"Bearer {plain}"}}
    paid = PaymentService().create_payment(invoice.id, Decimal("500"), date.today(), user.id)["payment"]
    form = {"period": "this_month", "project_ids": [invoice.project_id], "hours_layout": "none", "tax_rate": "0"}
    form.update(due_date="2030-01-31", currency_code="GEL")
    page_url, api_url = f"/invoices/{invoice.id}/step-1", f"/api/v1/invoices/{invoice.id}"

    assert authenticated_client.post(page_url, data=form).status_code == 409
    refused = authenticated_client.patch(api_url, json={"currency_code": "GEL"}, **api)
    assert (refused.status_code, refused.get_json()["error_code"]) == (409, "invoice_has_payments")
    assert authenticated_client.patch(api_url, json={"currency_code": "eur"}, **api).status_code == 200
    db.session.refresh(invoice)
    assert (invoice.currency_code, invoice.due_date == date(2030, 1, 31)) == ("EUR", False)

    assert PaymentService().update_payment(paid.id, user.id, status="pending")["success"]
    page = authenticated_client.post(page_url, data=form, follow_redirects=True).get_data(as_text=True)
    assert "Amounts were not converted. Check the prices" in page
    db.session.refresh(invoice)
    assert (invoice.currency_code, invoice.total_amount) == ("GEL", Decimal("1000.00"))


def test_edit_sent_invoice_keeps_currency(app, authenticated_client, invoice):
    invoice.status = "sent"
    invoice.currency_code = "EUR"
    db.session.commit()
    resp = authenticated_client.get(f"/invoices/{invoice.id}/edit")
    html = resp.get_data(as_text=True)
    assert 'id="stillEditable"' in html  # what can still change: due date, notes, terms
    assert 'name="currency_code"' not in html
    authenticated_client.post(
        f"/invoices/{invoice.id}/edit",
        data={"due_date": invoice.due_date.strftime("%Y-%m-%d"), "notes": "x", "currency_code": "USD"},
    )
    db.session.refresh(invoice)
    assert invoice.currency_code == "EUR"


def test_currency_helpers(app, invoice):
    from app.utils.invoice_currency import (
        currency_choices,
        default_currencies_by_client,
        default_currency_for_client,
        normalize_currency_code,
    )

    assert normalize_currency_code(" eur ") == "EUR"
    assert normalize_currency_code("euro") is None
    invoice.currency_code = "RUB"
    db.session.commit()
    settings = Settings.get_settings()
    assert default_currency_for_client(invoice.client_id, settings) == "RUB"
    assert default_currencies_by_client(settings)[invoice.client_id] == "RUB"
    assert "RUB" in currency_choices(settings)


@pytest.mark.parametrize("kind", ["expense", "cost", "new cost"])
def test_saving_a_form_keeps_the_currency(app, admin_authenticated_client, project, admin_user, kind):
    """A currency that was not in the list turned into EUR when the form was saved; a new cost is in the project's"""
    if kind == "expense":
        row = ExpenseFactory(user_fk=admin_user, project_fk=project, currency_code="GEL")
        db.session.commit()
        url = f"/expenses/{row.id}/edit"
    elif kind == "new cost":
        project.currency_code = "GEL"
        db.session.commit()
        url = f"/projects/{project.id}/costs/add"
    else:
        row = ProjectCost(project.id, admin_user.id, "Hosting", "services", 10, date.today(), currency_code="GEL")
        db.session.add(row)
        db.session.commit()
        url = f"/projects/{project.id}/costs/{row.id}/edit"
    html = admin_authenticated_client.get(url).get_data(as_text=True)
    select = re.search(r'<select[^>]*name="currency_code".*?</select>', html, re.S).group(0)
    assert re.findall(r'<option value="([A-Z]{3})"\s+selected', select) == ["GEL"]
    assert {"CHF", "EUR", "GBP", "USD", "PLN"} <= set(re.findall(r'value="([A-Z]{3})"', select))
