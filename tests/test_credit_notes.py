"""Phase 3 credit note tests."""

import re
from datetime import date, timedelta
from decimal import Decimal

import pytest
from factories import ApiTokenFactory, ClientFactory, ExpenseFactory, InvoiceFactory, InvoiceItemFactory


@pytest.fixture
def sent_invoice(app, user, project):
    from app import db

    client = ClientFactory(name="CN Client")
    db.session.commit()
    inv = InvoiceFactory(
        project_id=project.id,
        client_id=client.id,
        client_name=client.name,
        created_by=user.id,
        due_date=date.today() + timedelta(days=14),
        tax_rate=Decimal("20.00"),
    )
    inv.status = "sent"
    inv.tax_rate = Decimal("20.00")
    db.session.commit()
    InvoiceItemFactory(
        invoice_id=inv.id,
        description="Consulting",
        quantity=Decimal("10.00"),
        unit_price=Decimal("100.00"),
    )
    db.session.commit()
    inv.calculate_totals()
    db.session.commit()
    return inv


def test_full_credit_cancels_invoice_and_covers_outstanding(app, user, sent_invoice):
    from app import db
    from app.services.credit_note_service import CreditNoteService

    inv = sent_invoice
    assert inv.outstanding_amount > 0
    cn = CreditNoteService.create_full_credit(inv, user.id, reason="Full cancel")
    db.session.refresh(inv)
    db.session.refresh(cn)
    assert cn.status == "issued"
    assert cn.total_amount == inv.total_amount or cn.amount == inv.total_amount
    assert inv.status == "cancelled"
    assert inv.outstanding_amount <= Decimal("0.01")


def test_amount_credit_reduces_outstanding(app, user, sent_invoice):
    from app import db
    from app.services.credit_note_service import CreditNoteService

    inv = sent_invoice
    before = inv.outstanding_amount
    cn = CreditNoteService.create_amount_credit(
        inv, user.id, Decimal("50.00"), reason="Partial", description="Partial credit", auto_issue=True
    )
    db.session.refresh(inv)
    assert cn.status == "issued"
    assert inv.outstanding_amount == before - Decimal("50.00")
    assert inv.status != "cancelled"


def test_credit_note_pdf_endpoint(app, client, user, sent_invoice):
    from app.services.credit_note_service import CreditNoteService

    cn = CreditNoteService.create_amount_credit(
        sent_invoice, user.id, Decimal("25.00"), reason="PDF test", auto_issue=True
    )
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True
    resp = client.get(f"/credit-notes/{cn.id}/pdf")
    assert resp.status_code == 200
    assert resp.mimetype == "application/pdf"
    assert resp.data[:4] == b"%PDF"


def test_ubl_credit_note_contains_381(app, user, sent_invoice):
    from app.integrations.peppol import PeppolParty, build_peppol_ubl_credit_note_xml
    from app.services.credit_note_service import CreditNoteService

    cn = CreditNoteService.create_full_credit(sent_invoice, user.id, reason="UBL", auto_issue=True)
    supplier = PeppolParty(endpoint_id="123", endpoint_scheme_id="0088", name="Supplier")
    customer = PeppolParty(endpoint_id="456", endpoint_scheme_id="0088", name="Customer")
    xml, doc_id = build_peppol_ubl_credit_note_xml(cn, sent_invoice, supplier, customer)
    assert "381" in xml
    assert "CreditNote" in xml
    assert sent_invoice.invoice_number in xml
    assert doc_id == cn.credit_number


def test_fatturapa_credit_note_td04(app, user, sent_invoice):
    from app.models import Settings
    from app.services.credit_note_service import CreditNoteService
    from app.utils.fatturapa import build_fatturapa_credit_note_xml

    cn = CreditNoteService.create_amount_credit(sent_invoice, user.id, Decimal("10.00"), reason="TD04", auto_issue=True)
    settings = Settings.get_settings()
    xml_bytes, filename = build_fatturapa_credit_note_xml(cn, sent_invoice, settings, client=None)
    xml = xml_bytes.decode("utf-8") if isinstance(xml_bytes, (bytes, bytearray)) else xml_bytes
    assert "TD04" in xml
    assert "DatiFattureCollegate" in xml or sent_invoice.invoice_number in xml


# --- What a credit note settles ---------------------------------------------------------------------


@pytest.fixture
def invoice_of_1000(sent_invoice):
    from app import db

    sent_invoice.tax_rate = Decimal("0")
    sent_invoice.calculate_totals()
    db.session.commit()
    return sent_invoice


def _pay(invoice, amount):
    from app.services import PaymentService

    result = PaymentService().create_payment(invoice.id, Decimal(amount), date(2026, 1, 15), invoice.created_by)
    assert result["success"], result


def _credit(invoice, amount, issue=True):
    from app.services.credit_note_service import CreditNoteService

    return CreditNoteService.create_amount_credit(invoice, invoice.created_by, Decimal(amount), auto_issue=issue)


def _state(invoice):
    from app import db

    db.session.refresh(invoice)
    return invoice.amount_paid, invoice.payment_status, invoice.status, invoice.outstanding_amount


SETTLED = (Decimal("800.00"), "fully_paid", "paid", Decimal("0.00"))


@pytest.mark.integration
@pytest.mark.parametrize(
    "issued, payment_first, late_fee, state",
    [
        (True, True, 0, SETTLED),
        (True, False, 0, SETTLED),
        (False, True, 0, (Decimal("800.00"), "partially_paid", "sent", Decimal("200.00"))),
        (True, True, 5, (Decimal("800.00"), "partially_paid", "sent", Decimal("5.00"))),
    ],
)
def test_issued_credit_settles_any_order(app, invoice_of_1000, issued, payment_first, late_fee, state):
    """1,000 is settled by 800 and an issued note of 200, which pays a late fee first; a draft note counts nothing"""
    invoice_of_1000.late_fee_amount = late_fee
    if payment_first:
        _pay(invoice_of_1000, "800")
    _credit(invoice_of_1000, "200", issue=issued)
    if not payment_first:
        _pay(invoice_of_1000, "800")
    assert _state(invoice_of_1000) == state


@pytest.mark.integration
def test_full_credit_of_a_paid_invoice_is_given_once(app, user, invoice_of_1000):
    from app import db
    from app.models import CreditNote
    from app.services import InvoiceService
    from app.services.credit_note_service import CreditNoteError, CreditNoteService

    assert InvoiceService().transition_status(invoice_of_1000, "paid", actor_id=user.id)["success"]
    db.session.commit()

    assert CreditNoteService.create_full_credit(invoice_of_1000, user.id).status == "issued"
    with pytest.raises(CreditNoteError, match="is cancelled"):
        CreditNoteService.create_full_credit(invoice_of_1000, user.id)

    db.session.rollback()
    assert CreditNote.query.count() == 1
    # The client paid 1,000 and owes nothing: 1,000 is to be returned
    assert _state(invoice_of_1000) == (Decimal("1000.00"), "overpaid", "cancelled", Decimal("-1000.00"))


@pytest.mark.integration
def test_credit_older_than_212_still_counts(app, user, invoice_of_1000):
    """Notes from before statuses existed were given to clients; the migration labelled them drafts"""
    from app import db
    from app.models import CreditNote

    db.session.add(
        CreditNote(invoice_id=invoice_of_1000.id, credit_number="CN-OLD", amount=Decimal("200"), created_by=user.id)
    )
    db.session.flush()
    db.session.execute(db.text("UPDATE credit_notes SET total_amount = NULL"))
    db.session.commit()
    assert _state(invoice_of_1000)[3] == Decimal("800.00")


@pytest.mark.integration
def test_mark_as_paid_after_credit_records_what_was_left(app, user, invoice_of_1000):
    from app import db
    from app.services import InvoiceService

    _credit(invoice_of_1000, "200")
    assert InvoiceService().transition_status(invoice_of_1000, "paid", actor_id=user.id)["success"]
    db.session.commit()
    assert _state(invoice_of_1000) == SETTLED


@pytest.mark.integration
@pytest.mark.parametrize("received", [800, 900])
def test_paid_is_money_received(app, user, invoice_of_1000, received):
    """1,000 with 200 credited, paid in full or overpaid: the list and the report of the client agree"""
    from app.services import InvoiceService
    from app.services.client_report_service import build_report_data

    _credit(invoice_of_1000, "200")
    _pay(invoice_of_1000, received)
    summary = InvoiceService().list_invoices(user_id=user.id)["summary"]
    assert (summary["paid_amount"], summary["fully_paid_amount"], summary["outstanding_amount"]) == (
        received,
        received,
        0,
    )
    report = build_report_data(invoice_of_1000.client, {"invoices": [invoice_of_1000]})["invoice_summary"]
    assert (report["paid"], report["unpaid"]) == (received, 0)


@pytest.mark.api
@pytest.mark.integration
@pytest.mark.parametrize(
    "method, url, body",
    [
        ("patch", "invoices/{invoice}", {"currency_code": "USD"}),
        ("post", "payments", {"invoice_id": "{invoice}", "amount": 5}),
        ("patch", "payments/{payment}", {"status": "refunded"}),
        ("delete", "payments/{payment}", None),
        ("post", "credit-notes", {"invoice_id": "{invoice}", "amount": 100, "issue": True}),
        ("patch", "credit-notes/{note}", {"amount": 1}),
        ("delete", "credit-notes/{note}", None),
    ],
)
def test_api_keeps_the_money_of_another_user_closed(app, client, user, admin_user, invoice_of_1000, method, url, body):
    """Refused before anything is said about the invoice, such as 409 for an issued one, and nothing changes"""
    from app import db

    _pay(invoice_of_1000, "800")
    note = _credit(invoice_of_1000, "200")
    invoice_of_1000.created_by = admin_user.id
    _token, plain = ApiTokenFactory.create(user.id, scopes="write:invoices,write:payments")
    db.session.commit()
    ids = {"invoice": invoice_of_1000.id, "payment": invoice_of_1000.payments.one().id, "note": note.id}
    if body and "invoice_id" in body:
        body = {**body, "invoice_id": invoice_of_1000.id}

    response = getattr(client, method)(
        f"/api/v1/{url.format(**ids)}", json=body, headers={"Authorization": f"Bearer {plain}"}
    )

    assert response.status_code == (403 if url.startswith("invoices") else 404)
    assert _state(invoice_of_1000) == SETTLED
    assert (invoice_of_1000.payments.count(), invoice_of_1000.credits.count()) == (1, 1)


# --- A full credit note equals the invoice ---

LINE = {"unit_price": "1000.00"}
CORRECTION = {"unit_price": "-120.00"}
GOOD = {"name": "Router", "quantity": 2, "unit_price": "50.00"}
EXPENSE = {"title": "Hotel", "amount": "400.00", "tax_amount": "100.00"}


def _bill(invoice, lines=(), goods=(), expenses=(), **discount):
    """Replace everything billed on *invoice*, which has a tax of 20%, and recalculate it."""
    from app import db
    from app.models import ExtraGood

    invoice.items.delete()
    for field, value in discount.items():
        setattr(invoice, field, Decimal(value))
    for number, line in enumerate(lines, start=1):
        fields = {"quantity": "1", **line}
        InvoiceItemFactory(
            invoice_id=invoice.id, description=f"Line {number}", **{k: Decimal(v) for k, v in fields.items()}
        )
    for good in goods:
        db.session.add(ExtraGood(invoice_id=invoice.id, created_by=invoice.created_by, **good))
    for expense in expenses:
        ExpenseFactory(**{**expense, "amount": Decimal(expense["amount"])}).mark_as_invoiced(invoice.id)
    db.session.commit()
    invoice.calculate_totals()
    db.session.commit()


def _amounts(xml, tag):
    """The amounts in the elements *tag* of an e-invoice, whatever their namespace prefix."""
    text = xml.decode("utf-8") if isinstance(xml, bytes) else xml
    return [Decimal(value) for value in re.findall(rf"<(?:\w+:)?{tag}(?: [^>]*)?>([^<]+)</", text)]


def _flashes(client):
    with client.session_transaction() as sess:
        return sess.pop("_flashes", [])


@pytest.mark.integration
@pytest.mark.invoices
@pytest.mark.parametrize(
    "billed, total, credited",
    [
        pytest.param(
            {"lines": [LINE, CORRECTION], "discount_percent": "10"},
            "950.40",
            ["1000.00", "-120.00", "-88.00"],
            id="percent",
        ),
        pytest.param(
            {"lines": [LINE, CORRECTION], "discount_amount": "80"},
            "960.00",
            ["1000.00", "-120.00", "-80.00"],
            id="amount",
        ),
        pytest.param(
            {
                "lines": [{"unit_price": "100.05"}, {"unit_price": "200.05", "tax_rate": "10"}],
                "discount_percent": "10",
            },
            "306.10",
            ["100.05", "200.05", "-10.01", "-20.00"],
            id="two-tax-rates",
        ),
        pytest.param({"expenses": [EXPENSE]}, "600.00", ["500.00"], id="only-expenses"),
        pytest.param(
            {
                "lines": [LINE, CORRECTION, {"unit_price": "200.00", "tax_rate": "10"}],
                "goods": [GOOD],
                "expenses": [EXPENSE],
                "discount_percent": "10",
            },
            "1796.40",
            ["1000.00", "-120.00", "200.00", "100.00", "500.00", "-20.00", "-148.00"],
            id="everything",
        ),
        pytest.param(
            {"lines": [LINE, {"unit_price": "100.00", "discount_amount": "150"}]},
            "1140.00",
            ["1000.00", "-50.00"],
            id="line-discount-larger-than-the-line",
        ),
        pytest.param(
            {"lines": [LINE, {"unit_price": "120.00", "quantity": "0"}]},
            "1200.00",
            ["1000.00", "0.00"],
            id="zero-quantity",
        ),
    ],
)
def test_full_credit_note_covers_everything_billed(
    app, authenticated_client, user, sent_invoice, monkeypatch, billed, total, credited
):
    """The note, and every document made of it, equals the invoice and adds up."""
    from reportlab import rl_config

    from app import db
    from app.models import Settings
    from app.services.credit_note_service import CreditNoteService
    from app.utils.cii_invoice import CIIParty, build_cii_credit_note_xml
    from app.utils.fatturapa import build_fatturapa_credit_note_xml

    _bill(sent_invoice, **billed)
    assert sent_invoice.total_amount == Decimal(total)
    billed_totals = (sent_invoice.subtotal, sent_invoice.tax_amount, sent_invoice.total_amount)

    cn = CreditNoteService.create_full_credit(sent_invoice, user.id)
    db.session.expire_all()
    amounts = [item.total_amount for item in cn.items]
    assert amounts == [Decimal(amount) for amount in credited]
    assert (cn.subtotal, cn.tax_amount, cn.total_amount) == billed_totals
    assert (cn.amount, sum(amounts)) == (cn.total_amount, cn.subtotal)
    assert (sent_invoice.status, sent_invoice.outstanding_amount) == ("cancelled", Decimal("0.00"))

    ubl = authenticated_client.get(f"/credit-notes/{cn.id}/ubl").data
    assert _amounts(ubl, "LineExtensionAmount") == [cn.subtotal, *amounts]
    assert _amounts(ubl, "PayableAmount") == [cn.total_amount]

    fattura, _filename = build_fatturapa_credit_note_xml(cn, sent_invoice, Settings.get_settings())
    assert _amounts(fattura, "PrezzoTotale") == amounts
    assert _amounts(fattura, "ImportoTotaleDocumento") == [cn.total_amount]

    party = CIIParty(name="Example")
    cii, _sha = build_cii_credit_note_xml(cn, sent_invoice, party, party)
    assert _amounts(cii, "LineTotalAmount") == [*amounts, cn.subtotal]
    assert _amounts(cii, "GrandTotalAmount") == [cn.total_amount]

    monkeypatch.setattr(rl_config, "pageCompression", 0)  # leaves the text of the PDF readable
    pdf = authenticated_client.get(f"/credit-notes/{cn.id}/pdf").data.decode("latin-1")
    page = authenticated_client.get(f"/credit-notes/{cn.id}").get_data(as_text=True)
    for amount in [*amounts, cn.subtotal, cn.tax_amount, cn.total_amount]:
        assert f"{amount:.2f}" in pdf
        assert f"{amount:.2f}" in page


@pytest.mark.models
@pytest.mark.invoices
def test_credit_note_lines_keep_their_order(app, user, sent_invoice):
    """Without an order the database may return a changed row last, and the discount before the lines."""
    from app import db
    from app.services.credit_note_service import CreditNoteService

    _bill(sent_invoice, lines=[LINE, CORRECTION], discount_percent="10")
    cn = CreditNoteService.create_full_credit(sent_invoice, user.id)
    first, second, discount = cn.items
    first.position, discount.position = 2, 0
    db.session.commit()
    assert list(cn.items) == [discount, second, first]


@pytest.mark.routes
@pytest.mark.invoices
@pytest.mark.parametrize(
    "state, reason",
    [("cancelled", "is cancelled"), ("credited", "already has"), ("negative", "less than zero")],
)
def test_full_credit_note_is_refused_when_it_would_credit_too_much(
    app, authenticated_client, user, sent_invoice, state, reason
):
    """A cancelled, partly credited or negative invoice can only get a note for a fixed amount."""
    from app import db
    from app.services import InvoiceService
    from app.services.credit_note_service import CreditNoteService

    if state == "credited":
        CreditNoteService.create_amount_credit(sent_invoice, user.id, "200.00")
    elif state == "negative":
        _bill(sent_invoice, lines=[LINE, {"unit_price": "-1120.00"}])
    else:
        InvoiceService().transition_status(sent_invoice, "cancelled", actor_id=user.id, force=True)
        db.session.commit()
    before = (sent_invoice.status, sent_invoice.outstanding_amount, sent_invoice.credits.count())

    _flashes(authenticated_client)
    url = f"/credit-notes/create-from-invoice/{sent_invoice.id}"
    authenticated_client.post(url, data={"mode": "full"})
    [(category, message)] = _flashes(authenticated_client)
    assert category == "error"
    assert reason in message
    db.session.expire_all()
    assert (sent_invoice.status, sent_invoice.outstanding_amount, sent_invoice.credits.count()) == before

    authenticated_client.post(url, data={"mode": "amount", "amount": "10"})
    assert sent_invoice.credits.count() == before[2] + 1


@pytest.mark.integration
@pytest.mark.invoices
def test_exports_keep_the_line_amounts_of_an_older_credit_note(app, user, sent_invoice):
    """A note issued while negative lines counted as zero still adds up to its own total."""
    from app import db
    from app.models import Settings
    from app.services.credit_note_service import CreditNoteService
    from app.utils.fatturapa import build_fatturapa_credit_note_xml

    _bill(sent_invoice, lines=[LINE, CORRECTION])
    cn = CreditNoteService.create_full_credit(sent_invoice, user.id)
    _work, correction = cn.items
    correction.total_amount = Decimal("0")
    db.session.flush()
    cn.calculate_totals()
    db.session.commit()
    assert cn.total_amount == Decimal("1200.00")

    xml, _filename = build_fatturapa_credit_note_xml(cn, sent_invoice, Settings.get_settings())
    assert _amounts(xml, "PrezzoTotale") == [Decimal("1000.00"), Decimal("0.00")]


@pytest.mark.routes
@pytest.mark.invoices
@pytest.mark.parametrize("amount", ["-50.00", "0.001", "1e1000000", "NaN"])
def test_amount_credit_rejects_an_unusable_amount(app, authenticated_client, sent_invoice, amount):
    _flashes(authenticated_client)
    authenticated_client.post(
        f"/credit-notes/create-from-invoice/{sent_invoice.id}", data={"mode": "amount", "amount": amount}
    )
    assert _flashes(authenticated_client) == [("error", "Invalid amount.")]
    assert sent_invoice.credits.count() == 0
