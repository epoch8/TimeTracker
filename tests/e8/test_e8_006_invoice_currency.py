"""E8-006: an invoice prints and returns its own currency.

Invoice PDFs printed Settings.currency for every invoice, so a EUR invoice came out as "USD" when the
global setting was USD. The API accepted currency_code but did not return it. See design-docs/005.
"""

import io

import pytest

from app import db
from app.models import Settings

pytestmark = [pytest.mark.integration]


@pytest.fixture
def eur_invoice(app, invoice_with_items):
    invoice, _items = invoice_with_items
    settings = Settings.get_settings()
    settings.currency = "USD"
    invoice.currency_code = "EUR"
    db.session.commit()
    return invoice


def test_main_generator_uses_invoice_currency(app, eur_invoice):
    from app.utils.pdf_generator import InvoicePDFGenerator

    gen = InvoicePDFGenerator(eur_invoice, settings=Settings.get_settings())
    assert gen._format_currency(1234.5) == "1,234.50 EUR"


def test_fallback_generator_uses_invoice_currency(app, eur_invoice):
    from app.utils.pdf_generator_fallback import InvoicePDFGeneratorFallback

    gen = InvoicePDFGeneratorFallback(eur_invoice, settings=Settings.get_settings())
    assert gen._format_currency(1234.5) == "1,234.50 EUR"


def test_generator_falls_back_to_settings_currency(app, eur_invoice):
    from app.utils.pdf_generator import InvoicePDFGenerator

    class NoCurrency:
        currency_code = None

    gen = InvoicePDFGenerator(eur_invoice, settings=Settings.get_settings())
    gen.invoice = NoCurrency()
    assert gen._format_currency(1) == "1.00 USD"


def test_fallback_pdf_text_has_invoice_currency(app, eur_invoice):
    from pypdf import PdfReader

    from app.utils.pdf_generator_fallback import InvoicePDFGeneratorFallback

    pdf = InvoicePDFGeneratorFallback(eur_invoice, settings=Settings.get_settings()).generate_pdf()
    text = "".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages)
    assert "EUR" in text
    assert "USD" not in text


@pytest.fixture
def invoices_client(app, user):
    from app.models import ApiToken

    token, plain = ApiToken.create_token(user_id=user.id, name="invoices", scopes="read:invoices", expires_days=1)
    db.session.add(token)
    db.session.commit()
    c = app.test_client()
    c.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {plain}"
    return c


def test_api_returns_invoice_currency(app, invoices_client, eur_invoice):
    resp = invoices_client.get(f"/api/v1/invoices/{eur_invoice.id}")
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    data = data.get("invoice", data)
    assert data["currency_code"] == "EUR"


def test_to_dict_has_currency(app, eur_invoice):
    assert eur_invoice.to_dict()["currency_code"] == "EUR"


# --- Part B: choosing the currency in the web forms -------------------------------------------------
# Creating and editing a draft with a currency: tests/test_invoice_currency_form.py (step 1).


def _usd_settings():
    settings = Settings.get_settings()
    settings.currency = "USD"
    db.session.commit()


def test_create_form_offers_currency_select(app, authenticated_client, project):
    """New invoice, step 1 (``/invoices/new``): the currency select, and the client's default currency in
    the page data the script reads (its last invoice's currency, else the settings currency)."""
    import json
    import re

    _usd_settings()
    resp = authenticated_client.get("/invoices/new")
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert 'name="currency_code"' in html
    data = json.loads(re.search(r'id="stepOneData"[^>]*>(.*?)</script>', html, re.S).group(1))
    assert data["defaultCurrency"] == "USD"
    assert data["currencies"].get(str(project.client_id), data["defaultCurrency"]) == "USD"


def test_edit_sent_invoice_keeps_currency(app, authenticated_client, invoice):
    invoice.status = "sent"
    invoice.currency_code = "EUR"
    db.session.commit()
    resp = authenticated_client.get(f"/invoices/{invoice.id}/edit")
    assert 'name="currency_code"' not in resp.get_data(as_text=True)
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
