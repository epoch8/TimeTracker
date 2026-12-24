"""What a client reads about the prepayment: the PDF of an invoice paid from it, and the email with that PDF.

The amounts are those fixed on the invoice when it was issued, whatever is paid later.
"""

import io
import re
from decimal import Decimal
from unittest.mock import patch

import pytest
from factories import (
    ApiTokenFactory,
    ClientFactory,
    InvoiceFactory,
    InvoiceItemFactory,
    PrepaymentFactory,
    ProjectFactory,
)

from app import db
from app.models import Invoice, InvoiceHtmlTemplate, InvoicePDFTemplate, Payment, Settings
from app.utils.email import send_invoice_email
from app.utils.invoice_prepayment import template_hides_prepayment
from app.utils.pdf_generator import InvoicePDFGenerator
from app.utils.pdf_generator_fallback import InvoicePDFGeneratorFallback

pytestmark = [pytest.mark.integration, pytest.mark.invoices]

TEMPLATES = ("builtin:simple", "visual", "fallback")
LABELS = ("Already paid or credited", "Paid from prepayment", "Amount due", "Prepayment left after this invoice")


def _invoice(user, total, **values):
    client = ClientFactory(currency_code="USD")
    project = ProjectFactory(client_id=client.id)
    invoice = InvoiceFactory(
        client_id=client.id, project_id=project.id, created_by=user.id, currency_code="USD", tax_rate=0
    )
    InvoiceItemFactory(invoice_id=invoice.id, description="Research", quantity=1, unit_price=Decimal(total))
    invoice.calculate_totals()
    for name, value in values.items():
        setattr(invoice, name, value)
    db.session.commit()
    return invoice


def _fixed(drawn, due, left):
    """The columns of an invoice that was paid from a prepayment when it was issued"""
    amounts = {"prepayment_drawn": drawn, "prepayment_amount_due": due, "prepayment_balance_after": left}
    return {"status": "issued", **{name: Decimal(value) for name, value in amounts.items()}}


def _ticked(user, received, total, currency="USD"):
    """A draft that is to be paid from a prepayment of its client"""
    invoice = _invoice(user, total)
    invoice.prepayment_id = PrepaymentFactory(client=invoice.client, currency_code=currency, amount=received).id
    db.session.commit()
    return invoice


def _text(pdf):
    from pypdf import PdfReader

    text = "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages)
    return re.sub(r"(?<=\d)[,\s](?=\d{3}\.)", "", " ".join(text.split()))  # 4,800.00 and 4 800.00


def _amounts(text):
    """The amount printed next to each label that the text has"""
    found = {label: re.search(re.escape(label) + r"\W*(?:USD)?\W*([\d.]+)", text) for label in LABELS}
    return [match.group(1) if match else None for match in found.values()]


PARTLY = ("6000", _fixed("4800", "1200", "0"), [None, "4800.00", "1200.00", "0.00"])
# The client had paid 1,000 before the invoice was issued: nothing is due, not 1,000
CLIENT_PAID_BEFORE = ("3000", _fixed("2000", "0", "9000"), ["1000.00", "2000.00", "0.00", "9000.00"])


@pytest.mark.parametrize(
    "template, total, values, printed",
    [
        *((template, *case) for template in TEMPLATES for case in (PARTLY, CLIENT_PAID_BEFORE)),
        ("builtin:simple", "3000", {"status": "issued"}, [None] * 4),
        ("visual", "3000", {"status": "draft"}, [None] * 4),
    ],
)
def test_pdf_prints_what_was_fixed(app, admin_user, template, total, values, printed):
    if values["status"] == "draft":
        invoice = _ticked(admin_user, "12000", total)
    else:
        invoice = _invoice(admin_user, total, **values, amount_paid=Decimal(total))  # the rest was paid later
    generator = InvoicePDFGeneratorFallback if template == "fallback" else InvoicePDFGenerator
    pdf = generator(invoice, settings=Settings.get_settings())
    pdf.template_ref = template
    text = _text(pdf.generate_pdf())
    assert _amounts(text) == printed
    assert f"{total}.00" in text and "{{" not in text
    if template == "visual" and printed[1]:  # what the layout has below the total moves down
        assert text.index(LABELS[-1]) < text.index("Thank you for your business!")


@pytest.mark.parametrize(
    "total, values, paid, printed",
    [
        ("6000", _fixed("4800", "1200", "0"), "4800", [None, "4800.00", "1200.00", "0.00"]),
        # A reminder: the client has paid 500 since, so 700 is left
        ("6000", _fixed("4800", "1200", "0"), "5300", ["500.00", "4800.00", "700.00", "0.00"]),
        ("3000", {**_fixed("3000", "0", "9000"), "status": "paid"}, "3000", [None, "3000.00", "0.00", "9000.00"]),
        ("3000", {"status": "issued"}, "0", [None] * 4),
    ],
    ids=["partly", "client paid since", "covered", "no prepayment"],
)
def test_email_asks_for_what_is_left(app, admin_user, total, values, paid, printed):
    invoice = _invoice(admin_user, total, **values, amount_paid=Decimal(paid))
    with patch("app.utils.email.mail.send") as send:
        assert send_invoice_email(invoice, "client@example.com", sender_user=admin_user)[0]
    message = send.call_args.args[0]
    for text in (message.body, re.sub(r"<[^>]+>", " ", message.html)):
        assert f"USD {total}.00" in text
        assert _amounts(text) == printed
        assert ("There is nothing to pay for this invoice." in text) is (printed[2] == "0.00")
        assert ("Please remit payment by the due date." in text) is (printed[2] != "0.00")


@pytest.mark.parametrize(
    "template, hides",
    [
        ("payment code", False),
        ("no total", True),
        ("<p>To pay: {{ money(total) }}</p>", True),
        ("<p>To pay: {{ money(amount_due) }}</p>", False),
    ],
)
def test_own_template_asks_for_the_amount_due(app, admin_user, template, hides):
    """Or the user is told that it does not. The payment code never asks for the whole total again"""
    if template.startswith("<"):
        own = InvoiceHtmlTemplate(name="Own", source="created", html=template)
        db.session.add(own)
        db.session.flush()
        Settings.get_settings().invoice_pdf_template = own.ref
    else:
        own = InvoicePDFTemplate.get_template("A4")
        layout = own.get_template_json()
        layout["elements"].append({"type": "qr_code", "mode": "epc", "x": 50, "y": 650, "width": 80, "height": 80})
        if template == "no total":
            layout["elements"] = [e for e in layout["elements"] if "total_amount" not in e.get("text", "")]
        own.set_template_json(layout)
    invoice = _invoice(admin_user, "6000", **_fixed("4800", "1200", "0"))
    assert template_hides_prepayment(invoice) is hides
    with patch("app.utils.pdf_generator_reportlab.build_epc_sepa_qr_payload", return_value="code") as code:
        text = _text(InvoicePDFGenerator(invoice, settings=Settings.get_settings()).generate_pdf())
    assert ("1200.00" in text) is not hides
    assert all(call.kwargs["amount"] == 1200 for call in code.call_args_list) and code.called is ("<" not in template)


def _send(app, web, user, way, invoice):
    data = {"recipient_email": "client@example.com"}
    if way == "issue only":
        return web.post(f"/invoices/{invoice.id}/status", data={"new_status": "issued"})
    if way == "form":
        return web.post(f"/invoices/{invoice.id}/send-email", data=data)
    _token, plain = ApiTokenFactory.create(user.id, scopes="write:invoices")
    db.session.commit()
    headers = {"Authorization": f"Bearer {plain}"}
    return app.test_client().post(f"/api/v1/invoices/{invoice.id}/send-email", json=data, headers=headers)


@pytest.mark.parametrize("way", ["form", "api"])
def test_sending_issues_first_and_reports_it_once(app, admin_user, admin_authenticated_client, way):
    """Issued and paid from the prepayment, then the PDF. A failed email keeps that, sending again takes nothing more"""
    invoice = _ticked(admin_user, "12000", "3000")
    failed = _ticked(admin_user, "12000", "3000")
    with patch("app.utils.invoice_events.emit_invoice_event") as events, patch("app.utils.email.mail.send") as send:
        for _again in range(2):
            assert _send(app, admin_authenticated_client, admin_user, way, invoice).status_code == 200
            pdf = send.call_args.args[0].attachments[0].data
            assert _amounts(_text(pdf)) == [None, "3000.00", "0.00", "9000.00"]
        sent = [call.args[0] for call in events.call_args_list if call.args[0] == "invoice.sent"]
        assert sent == ["invoice.sent"]

        send.side_effect = RuntimeError("mail server down")
        assert _send(app, admin_authenticated_client, admin_user, way, failed).status_code >= 500
        send.side_effect = None
        assert _send(app, admin_authenticated_client, admin_user, way, failed).status_code == 200
    db.session.expire_all()
    for row in (invoice, failed):
        payments = Payment.query.filter_by(invoice_id=row.id).all()
        assert (row.status, [payment.amount for payment in payments]) == ("paid", [3000])


@pytest.mark.parametrize("way, status_code", [("form", 409), ("api", 409), ("issue only", 400)])
def test_reason_why_a_prepayment_does_not_fit_is_told(app, admin_user, admin_authenticated_client, way, status_code):
    invoice = _ticked(admin_user, "12000", "3000", currency="EUR")
    with patch("app.utils.email.mail.send") as send:
        response = _send(app, admin_authenticated_client, admin_user, way, invoice)
    body = response.get_json()
    assert (response.status_code, send.called) == (status_code, False)
    assert "The invoice is in USD and the prepayment is in EUR" in (body.get("message") or body["error"])
    db.session.expire_all()
    assert db.session.get(Invoice, invoice.id).status == "draft"
