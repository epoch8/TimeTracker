"""The totals of the expense list and of the expense dashboard keep each currency separate."""

import re
from decimal import Decimal

import pytest
from factories import ExpenseFactory, UserFactory

from app import db
from app.models import Settings

pytestmark = [pytest.mark.integration, pytest.mark.routes]


@pytest.mark.parametrize("url", ["/expenses", "/expenses/dashboard"])
@pytest.mark.parametrize(
    "expenses, total",
    [
        ([("100.00", "11.11", "USD"), ("33.33", "0", "EUR")], "EUR 33.33 USD 111.11"),
        ([("1000.00", "0", "EUR"), ("234.50", "0", "EUR")], "€ 1,234.50"),
        ([], "$ 0.00"),
    ],
    ids=["two currencies", "one currency", "no expenses"],
)
def test_expenses_are_added_up_per_currency(authenticated_client, user, project, url, expenses, total):
    """One currency is the one of the expenses, not the default one; expenses of others are not counted"""
    Settings.get_settings().currency = "USD"
    of_project = {"project_id": project.id, "client_id": project.client_id, "category": "travel"}
    ExpenseFactory(user_id=UserFactory().id, amount=Decimal("5.00"), currency_code="GEL", **of_project)
    for amount, tax, currency in expenses:
        values = {"amount": Decimal(amount), "tax_amount": Decimal(tax), "currency_code": currency}
        ExpenseFactory(user_id=user.id, **values, **of_project)
    db.session.commit()

    response = authenticated_client.get(url)

    assert response.status_code == 200
    page = " ".join(re.sub(r"<[^>]+>", " ", response.get_data(as_text=True)).split())
    assert f"Total Amount {total} " in page
    if url == "/expenses/dashboard" and expenses:
        assert f"By Category Travel {total} {len(expenses)} items" in page


def test_total_is_of_the_expenses_that_were_searched_for(authenticated_client, user, project):
    of_project = {"user_id": user.id, "project_id": project.id, "client_id": project.client_id, "currency_code": "EUR"}
    for title, amount in (("Taxi", "20.00"), ("Hotel", "300.00")):
        ExpenseFactory(title=title, amount=Decimal(amount), tax_amount=0, **of_project)
    db.session.commit()

    response = authenticated_client.get("/expenses?search=taxi")

    page = " ".join(re.sub(r"<[^>]+>", " ", response.get_data(as_text=True)).split())
    assert "Total Amount € 20.00 " in page
