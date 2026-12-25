"""The prepayment that a client sees: its own money, nothing internal, and rows that add up to what is left."""

import html
import re
from datetime import date
from decimal import Decimal

import pytest
from factories import InvoiceFactory, InvoiceItemFactory, PrepaymentFactory, UserFactory

from app import db
from app.models import Invoice, Prepayment, PrepaymentReceipt, Project, Settings, TimeEntry
from app.repositories.prepayment_repository import PrepaymentRepository
from app.services import InvoiceService, PaymentService
from app.services.credit_note_service import CreditNoteService
from app.services.currency_service import CurrencyService
from app.services.prepayment_service import PrepaymentService, ReceiptData

from .markers import foreign_markers, marker
from .test_portal_sections import choose, menu, open_pages
from .test_portal_switch import BOTH_LOGINS, save_card

pytestmark = [pytest.mark.integration, pytest.mark.routes, pytest.mark.security]

URL = "/client-portal/prepayment"


@pytest.fixture
def issue(world, admin_user):
    """``issue("ALFA", "3000", "21")``: an invoice in USD, paid from the client's prepayment when it is issued."""

    def make(code, amount, number, prepaid=True, status="issued"):
        records = world[code]
        invoice = InvoiceFactory(
            invoice_number=marker(code, number),
            project_fk=db.session.get(Project, records.project_id),
            created_by=admin_user.id,
            currency_code="USD",
            tax_rate=0,
            issue_date=date(2026, 12, 10),
        )
        InvoiceItemFactory(invoice_id=invoice.id, unit_price=Decimal(amount))
        invoice.calculate_totals()
        invoice.prepayment_id = records.prepayment_id if prepaid else None
        db.session.commit()
        if status != "draft":
            assert InvoiceService().transition_status(invoice, status)["success"]
            db.session.commit()
        return invoice

    return make


def words(page):
    """Text of a page or of its part, without the tags."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def blocks(browser):
    """Each prepayment on the page: its text, what it says is left, and the signed amounts of its rows."""
    response = browser.get(URL)
    assert response.status_code == 200
    found = []
    for block in re.findall(r"<section.*?</section>", response.text, re.S):
        left = re.search(r"Prepayment left ([\d,.]+) [A-Z]{3}", words(block)).group(1)
        rows = re.findall(r'data-label="Amount"[^>]*>\s*([+−][\d,.]+) ', block)
        found.append((words(block), money(left), [money(row) for row in rows]))
    return found


def money(text):
    return Decimal(text.replace(",", "").replace("−", "-"))


@BOTH_LOGINS
def test_statement(world, issue, portal_as, mode):
    first, last = issue("ALFA", "3000", "21"), issue("ALFA", "4200", "22")
    issue("BETA", "6543.21", "31")
    browser = portal_as("ALFA", mode)
    [(text, left, rows)] = blocks(browser)
    assert "Prepayment left 4,800.00 USD after invoice ZZALFA-22 of 2026-12-10" in text
    assert (left, rows) == (4800, [-4200, -3000, 12000])
    assert "2026-01-12" in text and marker("ALFA", "receipt") in text
    page = browser.get(URL).text
    assert all(f'href="/client-portal/invoices/{invoice.id}"' in page for invoice in (first, last))
    assert foreign_markers(page, "ALFA") == set() and "6,543.21" not in page and "5,456.79" not in page
    assert "prepayment" in menu(browser)


def test_nothing_internal_is_on_any_page(world, issue, portal_as):
    """Who recorded the money, a draft to be paid from it, and what is left after the work that is not billed yet."""
    prepayment = db.session.get(Prepayment, world["ALFA"].prepayment_id)
    who = UserFactory(username=marker("ALFA", "bookkeeper"), full_name=marker("ALFA", "bookkeeper"))
    prepayment.created_by = prepayment.receipts[0].created_by = who.id
    entry = TimeEntry.query.filter_by(project_id=world["ALFA"].project_id).one()
    entry.duration_seconds, entry.project.hourly_rate, entry.project.currency_code = 17 * 3600, Decimal("123"), "USD"
    draft = issue("ALFA", "2500", "23", status="draft")
    invoice = issue("ALFA", "3000", "21")
    assert PrepaymentService().our_balance(prepayment, Decimal("9000")).amount == 6909

    browser = portal_as("ALFA", "native")
    urls = open_pages() + [f"/client-portal/invoices/{invoice.id}"]
    seen = "".join(browser.get(url, follow_redirects=True).text for url in urls)
    assert "9,000.00" in seen
    for internal in (marker("ALFA", "note"), who.username, draft.invoice_number, "6909", "6,909", "6500", "6,500"):
        assert internal not in seen, internal


def _credit_note(invoice, staff, admin_user):
    CreditNoteService.issue_credit_note(CreditNoteService.create_amount_credit(invoice, admin_user.id, "400"))


def _reissue(invoice, staff, admin_user):
    data = {"action": "reissue", "reason": "Two hours too many"}
    assert staff.post(f"/invoices/{invoice.id}/correct", data=data).status_code == 302
    draft = Invoice.query.filter_by(status="draft", currency_code="USD").one()
    InvoiceItemFactory(invoice_id=draft.id, unit_price=Decimal("-120"))
    draft.calculate_totals()
    db.session.commit()
    assert InvoiceService().transition_status(draft, "issued")["success"]


def _cancel(invoice, staff, admin_user):
    data = {"action": "cancel", "reason": "Entered by mistake"}
    assert staff.post(f"/invoices/{invoice.id}/correct", data=data).status_code == 302


def _refund(invoice, staff, admin_user):
    prepayment = db.session.get(Prepayment, invoice.prepayment_id)
    data = ReceiptData(received_on=CurrencyService.today(), amount="800")
    assert PrepaymentService().add(prepayment, "refund", data, admin_user.id)["success"]


def _late_receipt(invoice, staff, admin_user):
    """Money that came before the invoice is recorded after it"""
    prepayment = db.session.get(Prepayment, invoice.prepayment_id)
    data = ReceiptData(received_on=date(2026, 3, 1), amount="500")
    assert PrepaymentService().add(prepayment, "receipt", data, admin_user.id)["success"]


def _extra(invoice, staff, admin_user):
    """The invoice was given its money back, and the client paid more than it needs"""
    staff.post(f"/invoices/{invoice.id}/prepayment/return")
    data = {"invoice_id": invoice.id, "amount": "4500", "status": "completed", "extra_to_prepayment": "1"}
    data["payment_date"] = CurrencyService.today().isoformat()
    assert staff.post("/payments/create", data=data).status_code == 302


@pytest.mark.parametrize(
    "change, expected, is_after_invoice",
    [
        (_credit_note, [-3800, 12000], False),
        (_reissue, [-4080, 12000], True),
        (_cancel, [12000], False),
        (_refund, [-800, -4200, 12000], False),
        (_late_receipt, [-4200, 500, 12000], False),
        (_extra, [300, 12000], False),
    ],
)
def test_rows_add_up_to_what_is_left(world, issue, portal_as, staff, admin_user, change, expected, is_after_invoice):
    """An invoice is named only while its PDF says the same amount, otherwise it is what is left today"""
    invoice = issue("ALFA", "4200", "22")
    change(invoice, staff, admin_user)
    db.session.commit()
    [(text, left, rows)] = blocks(portal_as("ALFA", "native"))
    assert rows == expected
    prepayment_id = world["ALFA"].prepayment_id
    assert left == sum(rows) == PrepaymentRepository().balances([prepayment_id])[prepayment_id]
    assert f"USD {'after invoice' if is_after_invoice else f'as of {CurrencyService.today()}'}" in text
    cancelled = db.session.get(Invoice, invoice.id).status == "cancelled"
    assert (invoice.display_number in text) is not cancelled


def test_each_prepayment_has_its_own_block(world, alfa, issue, portal_as):
    """Currencies are never added; money that came in another currency says how it is counted"""
    issue("ALFA", "4200", "22")
    receipt = PrepaymentReceipt(received_on=date(2026, 2, 3), amount=1000, original_currency="GEL")
    receipt.original_amount, receipt.exchange_rate, receipt.exchange_rate_text = (
        2700,
        Decimal("0.37"),
        "1 EUR = 2.7 GEL",
    )
    project = db.session.get(Project, world["ALFA"].project_id)
    PrepaymentFactory(client=alfa, project=project, currency_code="EUR", receipts=[receipt])
    db.session.commit()
    (general, _, rows), (own, own_left, own_rows) = blocks(portal_as("ALFA", "native"))
    assert (rows, own_left, own_rows) == ([-4200, 12000], 1000, [1000])
    assert "All projects · USD" in general and "7,800.00 USD" in general and "EUR" not in general
    assert (
        f"{project.name} · EUR" in own and f"1,000.00 EUR as of {CurrencyService.today()}" in own and "USD" not in own
    )
    assert "2,700.00 GEL at 1 EUR = 2.7 GEL" in own


@pytest.mark.parametrize("missing", ["prepayment", "module"])
def test_no_section_without_a_prepayment_or_with_the_module_off(world, portal_as, missing):
    if missing == "prepayment":
        prepayment = db.session.get(Prepayment, world["ALFA"].prepayment_id)
        db.session.delete(prepayment.receipts[0])
        db.session.delete(prepayment)
    else:
        Settings.get_settings().disabled_module_ids = ["prepayments"]
    db.session.commit()
    browser = portal_as("ALFA", "native")
    response = browser.get(URL)
    assert response.status_code == 404 and "12,000.00" not in response.text
    assert "prepayment" not in menu(browser)


def test_invoice_paid_from_the_prepayment_says_so(world, alfa, issue, portal_as, staff, admin_user):
    """Also with the section closed: it is how the invoice was paid. What is left is then on no page"""
    returned = issue("ALFA", "100", "24")
    staff.post(f"/invoices/{returned.id}/prepayment/return")
    PaymentService().create_payment(returned.id, Decimal("100"), CurrencyService.today(), admin_user.id)
    whole, mixed = issue("ALFA", "2500", "21"), issue("ALFA", "9800", "22")
    PaymentService().create_payment(mixed.id, Decimal("300"), CurrencyService.today(), admin_user.id)
    _credit_note(mixed, staff, admin_user)
    unpaid = issue("ALFA", "100", "23", prepaid=False)
    unpaid.amount_paid = None  # as in old records
    whole.issue_date = CurrencyService.today()  # the dashboard lists the latest five
    PrepaymentService().add(
        db.session.get(Prepayment, world["ALFA"].prepayment_id),
        "receipt",
        ReceiptData(received_on=CurrencyService.today(), amount="1234.56"),
        admin_user.id,
    )
    db.session.commit()
    choose(alfa, show_prepayment=False)
    browser = portal_as("ALFA", "native")
    listed = words(browser.get("/client-portal/invoices").text)
    statuses = {"21": "Paid from prepayment", "22": "Fully Paid", "23": "Unpaid", "24": "Fully Paid"}
    for number, status in statuses.items():
        assert re.search(rf"{marker('ALFA', number)} [^Z]*{status} View", listed), number
    assert "ZZALFA-21 Paid from prepayment" in words(browser.get("/client-portal/dashboard").text)
    page = words(browser.get(f"/client-portal/invoices/{mixed.id}").text)
    assert "Status: Fully Paid" in page
    assert "Paid from prepayment: 9100.00 USD Paid: 300.00 USD Credit Notes: 400.00 USD" in page
    assert "Outstanding: 100.00 USD" in words(browser.get(f"/client-portal/invoices/{unpaid.id}").text)
    assert "Paid: 100.00 USD" in words(browser.get(f"/client-portal/invoices/{returned.id}").text)
    page = words(browser.get(f"/client-portal/invoices/{whole.id}").text)
    assert "Status: Paid from prepayment" in page and "Paid: " not in page
    seen = "".join(browser.get(url, follow_redirects=True).text for url in open_pages({"prepayment"}))
    for hidden in ("1,234.56", "1234.56", "1,634.56", "1634.56"):  # the last receipt and what is left
        assert hidden not in seen, hidden


def test_closed_invoices_are_named_without_a_link(alfa, issue, portal_as):
    invoice = issue("ALFA", "4200", "22")
    choose(alfa, show_invoices=False)
    browser = portal_as("ALFA", "native")
    [(text, _, _)] = blocks(browser)
    assert "after invoice ZZALFA-22 of 2026-12-10" in text
    assert f"/client-portal/invoices/{invoice.id}" not in browser.get(URL).text


def test_card_offers_the_section_with_the_module_on(alfa, staff):
    """With the module off there is no tick, and saving the card for another reason chooses nothing"""

    def save_as_shown(disabled):
        Settings.get_settings().disabled_module_ids = disabled
        db.session.commit()
        page = staff.get(f"/clients/{alfa.id}/edit").text
        sent = re.findall(r'name="portal_sections" value="(\w+)" checked', page)
        save_card(staff, alfa, portal_sections=sent, portal_time="all")
        return 'value="prepayment"' in page, alfa.portal_customization.show_prepayment

    assert save_as_shown(disabled=["prepayments"]) == (False, None)
    assert save_as_shown(disabled=[]) == (True, True)
    choose(alfa, show_prepayment=False)
    assert save_as_shown(disabled=["prepayments"]) == (False, False)
