"""Pages for the prepayments of a client: the card on the client page and the form for a receipt."""

import re
from datetime import timedelta

import pytest
from factories import ClientFactory, ProjectFactory

from app import db
from app.models import Permission, Prepayment, PrepaymentReceipt, Role, Settings
from app.services.currency_service import CurrencyService
from app.services.prepayment_service import PrepaymentService, ReceiptData, Target

pytestmark = [pytest.mark.routes]

NEW = "/clients/{}/prepayments/new?target=USD"


@pytest.fixture
def usd_client(app, test_client):
    test_client.currency_code = "USD"
    db.session.commit()
    return test_client


def _form(amount="12000", **values):
    return {"received_on": CurrencyService.today().isoformat(), "amount": amount, **values}


def _prepayment(client, amount="12000", project=None):
    data = ReceiptData(received_on=CurrencyService.today(), amount=amount)
    result = PrepaymentService().create(client, Target("USD", project), data, None)
    db.session.commit()
    return result["prepayment"]


def test_record_money_and_see_what_is_left(usd_client, admin_authenticated_client):
    web, page = admin_authenticated_client, f"/clients/{usd_client.id}"
    assert "Record prepayment" in web.get(page).get_data(as_text=True)
    form_page = web.get(f"{page}/prepayments/new?target=USD")
    assert (form_page.status_code, 'name="amount"' in form_page.get_data(as_text=True)) == (200, True)

    # The rate of the day is filled in to be checked, and looked up again when the date is corrected
    values = _form("", original_amount="25857", original_currency="GEL", reference="PO-1")
    today = CurrencyService.today()
    days = [(today, "2.5857", "10000.00"), (today - timedelta(days=10), "2.7", "9576.67")]
    for day, rate, _amount in days:
        CurrencyService.save_manual_rate("USD", "GEL", day, rate)
    for day, rate, amount in days:
        values["received_on"] = day.isoformat()
        asked = web.post(f"{page}/prepayments/new?target=USD", data=values)
        html = asked.get_data(as_text=True)
        assert (asked.status_code, f'value="{rate}"' in html, f'value="{amount}"' in html) == (409, True, True)
        assert f"the rate of {day} is 1 USD = {rate} GEL" in html
        day_rate = re.search('name="day_rate" value="([^"]+)"', html)[1]
        values.update(rate=rate, rate_base="USD", amount=amount, day_rate=day_rate)
    saved = web.post(f"{page}/prepayments/new?target=USD", data=values, follow_redirects=True)
    html = saved.get_data(as_text=True)
    for text in ("9,576.67 USD", "1 USD = 2.7 GEL", "25,857.00 GEL", "PO-1"):
        assert text in html
    prepayment = Prepayment.query.one()
    assert (prepayment.client_id, prepayment.project_id, prepayment.currency_code) == (usd_client.id, None, "USD")
    form_page = web.get(f"{page}/prepayments/{prepayment.id}/receipts/{prepayment.receipts[0].id}")
    assert 'value="2.7"' in form_page.get_data(as_text=True)


def test_same_receipt_is_saved_after_a_confirmation(usd_client, admin_authenticated_client):
    prepayment = _prepayment(usd_client)
    url = f"/clients/{usd_client.id}/prepayments/{prepayment.id}/receipts/new"
    asked = admin_authenticated_client.post(url, data=_form())
    assert (asked.status_code, "Save anyway" in asked.get_data(as_text=True)) == (409, True)
    other = admin_authenticated_client.post(url, data=_form(reference="PO-2", confirm="another amount"))
    assert other.status_code == 302  # another reference: nothing to ask
    confirm = f"{CurrencyService.today().isoformat()}/12000//"
    assert admin_authenticated_client.post(url, data=_form(confirm=confirm)).status_code == 302
    assert PrepaymentReceipt.query.count() == 3


def test_card_and_forms_say_what_can_be_done(usd_client, admin_authenticated_client):
    web, page = admin_authenticated_client, f"/clients/{usd_client.id}"
    project = ProjectFactory(client_id=usd_client.id)
    whole = _prepayment(usd_client, "1000")
    card = web.get(page).get_data(as_text=True)
    assert ("New prepayment for" in card, "Another prepayment can be started" in card) == (False, True)

    receipts = f"{page}/prepayments/{whole.id}/receipts"
    edited = web.post(f"{receipts}/{whole.receipts[0].id}", data=_form("300"), follow_redirects=True)
    html = edited.get_data(as_text=True)
    assert ("The record is saved: 300.00 USD" in html, "Money received:" in html) == (True, False)

    can_be_returned = "Up to 300.00 USD can be returned"
    assert can_be_returned in web.get(f"{receipts}/new?kind=refund").get_data(as_text=True)
    assert "can be returned" not in web.get(f"{receipts}/new").get_data(as_text=True)
    web.post(f"{receipts}/new?kind=refund", data=_form("300"))
    refund = PrepaymentReceipt.query.filter_by(kind="refund").one()
    assert can_be_returned in web.get(f"{receipts}/{refund.id}").get_data(as_text=True)  # with its own amount
    refused = web.post(f"{receipts}/{refund.id}", data=_form("400")).get_data(as_text=True)
    assert ("Only 0.00 USD is left" in refused, "can be returned" in refused) == (True, False)

    _prepayment(usd_client, "500", project)
    assert web.get(page).get_data(as_text=True).count("Record money received") == 1  # not in the empty one


def test_switched_off_module_keeps_the_money(usd_client, admin_authenticated_client):
    prepayment = _prepayment(usd_client)
    Settings.get_settings().disabled_module_ids = ["prepayments"]
    db.session.commit()
    web, page = admin_authenticated_client, f"/clients/{usd_client.id}"
    assert "Record prepayment" not in web.get(page).get_data(as_text=True)
    web.post(f"{page}/prepayments/{prepayment.id}/receipts/new", data=_form("5"))
    assert "prepayment" in web.post(f"{page}/delete", follow_redirects=True).get_data(as_text=True)
    assert PrepaymentService().balance(prepayment) == 12000


def test_who_can_open_the_pages(usd_client, scope_restricted_user, scope_restricted_authenticated_client):
    web = scope_restricted_authenticated_client
    other = ClientFactory(currency_code="USD")
    own, foreign = _prepayment(usd_client), _prepayment(other, project=ProjectFactory(client_id=other.id))
    new = "/clients/{}/prepayments/{}/receipts/new"
    record = f"/clients/{usd_client.id}/prepayments/{own.id}/receipts/{own.receipts[0].id}"
    for url in (new.format(usd_client.id, own.id), record, f"{record}/delete", NEW.format(usd_client.id)):
        assert web.post(url, data=_form("1")).status_code == 403  # no permission
    assert "12,000.00 USD" not in web.get(f"/clients/{usd_client.id}").get_data(as_text=True)

    role = Role(name="accountant")
    role.permissions.append(Permission.query.filter_by(name="manage_payments").one())
    scope_restricted_user.roles.append(role)
    db.session.commit()
    assert "12,000.00 USD" in web.get(f"/clients/{usd_client.id}").get_data(as_text=True)
    assert web.get(new.format(usd_client.id, own.id)).status_code == 200
    assert web.get(new.format(other.id, foreign.id)).status_code == 403  # not a client of this person
    receipt_id = foreign.receipts[0].id
    for url in (
        new.format(usd_client.id, foreign.id),  # money of another client under the address of the own one
        f"/clients/{usd_client.id}/prepayments/{own.id}/receipts/{receipt_id}",
        f"{NEW.format(usd_client.id)}-{foreign.project_id}",
    ):
        assert web.post(url, data=_form("1")).status_code == 404
    assert web.post(f"/clients/{usd_client.id}/prepayments/{own.id}/receipts/{receipt_id}/delete").status_code == 404
    assert PrepaymentReceipt.query.count() == 2

    # Somebody who sees only the projects they created: nothing tells about money for another project
    PrepaymentService().delete(own, own.receipts[0].id)
    names = ("manage_payments", "view_own_clients", "view_own_projects")
    role.permissions = Permission.query.filter(Permission.name.in_(names)).all()
    scope_restricted_user.roles = [role]
    usd_client.created_by = scope_restricted_user.id
    _prepayment(usd_client, "7777.77", ProjectFactory(client_id=usd_client.id, name="Hidden project"))
    mine = ProjectFactory(client_id=usd_client.id, name="Own project", created_by=scope_restricted_user.id)
    _prepayment(usd_client, "500", mine)
    refused = web.post(NEW.format(usd_client.id), data=_form("1"))
    card = web.get(f"/clients/{usd_client.id}").get_data(as_text=True)
    assert (refused.status_code, "500.00 USD" in card, "(estimate)" in card) == (409, True, False)
    for html in (refused.get_data(as_text=True), card):
        assert "Hidden project" not in html and "7,777.77" not in html
