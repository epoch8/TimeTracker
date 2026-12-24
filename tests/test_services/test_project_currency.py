"""Currency of a client and of a project.

A project uses its own currency, else its client's, else none: then everything works as before, in the
currency from the settings. Once there are hours or documents, their amounts are in that currency, so it
can be filled in for the first time but no longer changed.
"""

from datetime import date
from decimal import Decimal

import pytest
from factories import (
    ApiTokenFactory,
    ClientFactory,
    ExpenseFactory,
    InvoiceFactory,
    ProjectFactory,
    RecurringInvoiceFactory,
    TimeEntryFactory,
)

from app import db
from app.models import ProjectCost
from app.services import ClientService, ProjectService

pytestmark = [pytest.mark.integration]


def _project(client_currency=None, project_currency=None):
    client = ClientFactory(currency_code=client_currency)
    return ProjectFactory(client_id=client.id, currency_code=project_currency)


def _with_hours(project, user):
    TimeEntryFactory(user_fk=user, project_fk=project)
    db.session.commit()
    return project


@pytest.mark.parametrize(
    "client_currency, project_currency, new, error",
    [
        ("USD", None, "EUR", "currency_change_blocked"),
        ("USD", None, "usd", None),  # the same currency, now written on the project
        (None, None, "EUR", None),  # filled in for the first time
        (None, "USD", "", "currency_change_blocked"),
        ("USD", "USD", "", None),  # the client's currency is the same
        (None, None, "UDS", "invalid_currency"),
    ],
)
def test_currency_of_a_project_with_hours(app, user, client_currency, project_currency, new, error):
    project = _with_hours(_project(client_currency, project_currency), user)
    result = ProjectService().update_project(project.id, user.id, currency_code=new)
    assert result.get("error") == error
    assert project.currency_code == (project_currency if error else new.upper() or None)


def test_moving_to_a_client_in_another_currency(app, user):
    """The project has no currency of its own: a cost of 100 USD would become 100 EUR."""
    project = _project("USD")
    db.session.add(ProjectCost(project.id, user.id, "Hosting", "services", 100, date.today(), currency_code="USD"))
    other = ClientFactory(currency_code="EUR")
    db.session.commit()
    result = ProjectService().update_project(project.id, user.id, client_id=other.id)
    assert (result["success"], result["error"]) == (False, "currency_change_blocked")
    assert project.effective_currency == "USD"


@pytest.mark.parametrize("document", [None, "invoice", "expense", "cost"])
def test_documents_lock_the_currency_too(app, user, document):
    """Of the project, and of its client"""
    project = _project("USD", "USD")
    if document == "cost":
        db.session.add(ProjectCost(project.id, user.id, "Hosting", "services", 100, date.today()))
    elif document:
        factory = {"invoice": InvoiceFactory, "expense": ExpenseFactory}[document]
        factory(client_id=project.client_id, project_id=project.id)
    db.session.commit()
    for service, row in (
        (ClientService().update_client, project.client_obj),
        (ProjectService().update_project, project),
    ):
        assert service(row.id, user.id, currency_code="EUR")["success"] is (document is None)


def test_client_currency_locked_after_first_hours(app, user, admin_authenticated_client):
    project = _with_hours(_project("USD"), user)
    client = project.client_obj
    form = {"name": client.name, "currency_code": "EUR", "billable": "on"}
    page = admin_authenticated_client.post(f"/clients/{client.id}/edit", data=form, follow_redirects=True)
    assert "Set the currency on the project instead" in page.get_data(as_text=True)
    db.session.refresh(client)
    assert client.currency_code == "USD"

    # A new project of the same client may be in another currency
    # (its form knows the currency of the client's rate, to not fill in USD as EUR)
    for url in ("/projects/create", f"/projects/{project.id}/edit"):
        assert 'data-currency="USD"' in admin_authenticated_client.get(url).get_data(as_text=True)
    form = {"name": "Site in euro", "client_id": client.id, "currency_code": "EUR", "billable": "on"}
    admin_authenticated_client.post("/projects/create", data=form)
    assert client.projects.filter_by(name="Site in euro").one().effective_currency == "EUR"


def test_first_fill_counts_records_in_other_currencies(app, admin_authenticated_client):
    """Filling in USD: one unbilled expense of 270 EUR and one active recurring invoice in EUR need a look"""
    project = _project()
    client_id = project.client_id
    for currency, invoiced in (("EUR", False), ("usd", False), ("EUR", True)):
        expense = ExpenseFactory(project_fk=project, amount=Decimal("270"), billable=True, currency_code=currency)
        expense.invoiced = invoiced
    RecurringInvoiceFactory(project_fk=project, client_id=client_id, currency_code="EUR")
    RecurringInvoiceFactory(project_fk=project, client_id=client_id, currency_code="EUR", is_active=False)
    db.session.commit()
    form = {"name": project.name, "client_id": client_id, "currency_code": "USD", "billable": "on"}
    page = admin_authenticated_client.post(f"/projects/{project.id}/edit", data=form, follow_redirects=True)
    html = page.get_data(as_text=True)
    assert "1 unbilled expense or cost is in EUR. Check its currency." in html
    assert "1 active recurring invoice is in EUR. Check its currency." in html
    assert "is in usd" not in html


@pytest.mark.parametrize("kind", ["project", "client"])
def test_api_currency_of_projects_and_clients(app, client, admin_user, kind):
    project = _with_hours(_project("USD", "USD"), admin_user)
    _token, plain = ApiTokenFactory.create(admin_user.id, scopes="write:projects,write:clients")
    db.session.commit()
    row = {"project": project, "client": project.client_obj}[kind]
    url = f"/api/v1/{kind}s"
    api = {"headers": {"Authorization": f"Bearer {plain}"}}

    refused = client.patch(f"{url}/{row.id}", json={"currency_code": "EUR"}, **api)
    assert (refused.status_code, refused.get_json()["error_code"]) == (409, "currency_change_blocked")
    invalid = client.patch(f"{url}/{row.id}", json={"currency_code": 978}, **api)
    assert (invalid.status_code, "currency_code" in invalid.get_json()["errors"]) == (400, True)

    new = {"name": "New one", "client_id": project.client_id, "currency_code": "eur"}
    created = client.post(url, json=new, **api)
    assert (created.status_code, created.get_json()[kind]["currency_code"]) == (201, "EUR")
    assert client.post(url, json={**new, "name": "Wrong", "currency_code": "EURO"}, **api).status_code == 400
