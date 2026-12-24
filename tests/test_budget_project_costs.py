"""Budget used must include project costs, as the burn rate and the docs already do.

Worked example, budget EUR 10,000, all within the last 30 days:

    6 days x 10 h x EUR 100    6,000
    subcontractor, billable    5,000
                              ------
    budget used               11,000  -> 110%, over budget
"""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from factories import ExpenseFactory, ProjectFactory
from flask import g

from app import db
from app.models import BudgetAlert, Client, Project, ProjectCost, Settings, TimeEntry
from app.services.project_health_service import ProjectHealthService

pytestmark = [pytest.mark.unit, pytest.mark.routes]

TODAY = date(2026, 6, 15)


@pytest.fixture(autouse=True)
def midday(app, time_freezer):
    time_freezer("2026-06-15 12:00:00")


@pytest.fixture
def project(app, client, admin_user):
    Settings.get_settings().currency = "EUR"
    acme = Client(name="Acme")
    db.session.add(acme)
    db.session.flush()
    project = Project(name="Site", client_id=acme.id, hourly_rate=100, budget_amount=10000)
    db.session.add(project)
    db.session.flush()
    for days in range(1, 7):
        start = datetime(2026, 6, 15, 8) - timedelta(days=days)
        db.session.add(
            TimeEntry(
                user_id=admin_user.id,
                project_id=project.id,
                start_time=start,
                end_time=start + timedelta(hours=10),
                billable=True,
            )
        )
    db.session.commit()

    g.pop("_login_user", None)
    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_user.id)
        sess["_fresh"] = True
    return project


def _cost(project, amount, currency="EUR", billable=True):
    db.session.add(
        ProjectCost(
            project_id=project.id,
            user_id=project.time_entries.first().user_id,
            description="Subcontractor",
            category="services",
            amount=amount,
            cost_date=TODAY - timedelta(days=1),
            billable=billable,
            currency_code=currency,
        )
    )
    db.session.commit()


def _get(client, url):
    response = client.get(url)
    assert response.status_code == 200
    return response


def test_status_includes_billable_costs(client, project):
    _cost(project, "5000")
    status = _get(client, f"/api/budget/status/{project.id}").get_json()
    assert status["consumed_amount"] == 11000.0
    assert status["remaining_amount"] == -1000.0
    assert status["consumed_percentage"] == 110.0
    assert status["status"] == "over_budget"
    assert status["costs_not_counted"] == {}


def test_costs_can_trigger_the_over_budget_alert(client, project):
    _cost(project, "5000")
    response = client.post(f"/api/budget/check-alerts/{project.id}")
    assert response.status_code == 200
    alert = BudgetAlert.query.filter_by(project_id=project.id).one()
    assert alert.alert_type == "over_budget"
    assert alert.consumed_amount == Decimal("11000.00")


def test_completion_estimate_uses_the_same_costs_on_both_sides(client, project):
    """Budget 20,000 - 11,000 used = 9,000; 9,000 / (11,000 / 30 per day) = 24.5 days."""
    project.budget_amount = Decimal("20000")
    _cost(project, "5000")
    estimate = _get(client, f"/api/budget/completion-estimate/{project.id}").get_json()
    assert estimate["consumed_amount"] == 11000.0
    assert estimate["remaining_budget"] == 9000.0
    assert estimate["days_remaining"] == 24


def test_project_list_shows_the_same_percentage(client, project):
    _cost(project, "5000")
    html = _get(client, "/projects").get_data(as_text=True)
    assert re.search(r">\s*110(\.0)?%\s*<", html)
    assert not re.search(r">\s*60(\.0)?%\s*<", html)


def test_non_billable_costs_are_left_out(client, project):
    _cost(project, "900", billable=False)
    status = _get(client, f"/api/budget/status/{project.id}").get_json()
    assert status["consumed_amount"] == 6000.0
    assert status["costs_not_counted"] == {}


def test_other_currencies_are_listed_and_never_added(client, project):
    _cost(project, "1000", currency="eur")
    _cost(project, "400", currency="USD")
    _cost(project, "50", currency="GBP")

    status = _get(client, f"/api/budget/status/{project.id}").get_json()
    assert status["consumed_amount"] == 7000.0
    assert status["costs_not_counted"] == {"GBP": 50.0, "USD": 400.0}

    burn = _get(client, f"/api/budget/burn-rate/{project.id}").get_json()
    assert burn["period_total"] == 7000.0

    trends = _get(client, f"/api/budget/cost-trends/{project.id}").get_json()
    assert sum(period["cost"] for period in trends["periods"]) == 7000.0

    html = _get(client, f"/budget/project/{project.id}").get_data(as_text=True)
    note = re.search(r"Project costs in other currencies are not included:(.*?)</p>", html, re.S).group(1)
    assert note.split() == ["GBP", "50.00", "+", "USD", "400.00"]


def test_page_has_no_currency_note_without_such_costs(client, project):
    _cost(project, "5000")
    html = _get(client, f"/budget/project/{project.id}").get_data(as_text=True)
    assert "Project costs in other currencies" not in html


def test_budget_currency_follows_settings(client, project):
    Settings.get_settings().currency = "USD"
    _cost(project, "400", currency="USD")
    _cost(project, "5000", currency="EUR")
    status = _get(client, f"/api/budget/status/{project.id}").get_json()
    assert status["consumed_amount"] == 6400.0
    assert status["costs_not_counted"] == {"EUR": 5000.0}


def test_summary_of_projects_in_two_currencies_has_no_single_total(client, project):
    ProjectFactory(client_id=project.client_id, budget_amount=Decimal("500"), currency_code="USD")
    db.session.commit()
    summary = _get(client, "/api/budget/summary").get_json()
    assert summary["total_budget"] is summary["total_consumed"] is None
    assert summary["by_currency"] == {
        "EUR": {"total_budget": 10000.0, "total_consumed": 6000.0},
        "USD": {"total_budget": 500.0, "total_consumed": 0.0},
    }


@pytest.mark.parametrize(
    "currency, used, not_counted", [("USD", 6200.0, {"EUR": 100.0}), (None, 6100.0, {"USD": 200.0})]
)
def test_budget_in_the_currency_of_the_project(client, project, currency, used, not_counted):
    """The setting is EUR. A project in USD counts and shows USD; without a currency nothing changes."""
    project.currency_code = currency
    _cost(project, "200", currency="USD")
    _cost(project, "100", currency="EUR")
    status = _get(client, f"/api/budget/status/{project.id}").get_json()
    assert (status["consumed_amount"], status["costs_not_counted"]) == (used, not_counted)
    summary = _get(client, "/api/budget/summary").get_json()
    assert summary["by_currency"] == {currency or "EUR": {"total_budget": 10000.0, "total_consumed": used}}

    shown, other = ("$", "€") if currency else ("€", "$")
    for url in (f"/budget/project/{project.id}", f"/projects/{project.id}"):
        html = _get(client, url).get_data(as_text=True)
        assert f"{shown} 10,000.00" in html
        assert f"{other} 10,000.00" not in html


@pytest.mark.parametrize(
    "currency, total, listed, used, notes",
    [
        ("USD", "$ 200.00", ">200.00 USD<", 6200.0, ["100.00", "130.00"]),
        (None, "€ 300.00", ">300.00<", 6330.0, []),
    ],
)
def test_totals_in_the_currency_of_the_project(client, project, currency, total, listed, used, notes):
    """Costs of 200 USD and 100 EUR, an expense of 30 EUR: a project in USD says which EUR it leaves out"""
    project.currency_code = currency
    ExpenseFactory(project_fk=project, amount=Decimal("30"), tax_amount=Decimal("0"), currency_code="EUR")
    _cost(project, "200", currency="usd")  # as the API may store it
    _cost(project, "100", currency="EUR")

    noted = []
    for page, amount in (("", total), ("/dashboard", total), ("/costs", listed), ("/health", "Budget burn")):
        html = _get(client, f"/projects/{project.id}{page}").get_data(as_text=True)
        assert amount in html
        added_up = re.search(r"[$€] 300\.00|>300\.00( USD)?<", html)
        assert bool(added_up) is (currency is None and page != "/health")
        noted += re.findall(r"Amounts in other currencies are not included:\s*EUR (\S+)\s*</p>", html)
    assert sorted(set(noted)) == notes
    assert len(noted) == (5 if notes else 0)  # the project page has it at the budget and at the costs
    assert ProjectHealthService.get_health(project)["budget"]["consumed"] == used
    assert project.to_dict()["amounts_not_counted"] == ({"EUR": 100.0} if notes else {})


def test_hours_left_out_are_named_next_to_every_budget(client, project):
    """60 h at the client's 50 fill the USD budget of the project, until the client's rate is said to be in EUR"""
    project.currency_code, project.hourly_rate = "USD", None
    project.client_obj.default_hourly_rate = Decimal("50")
    db.session.commit()

    def used():
        status = _get(client, f"/api/budget/status/{project.id}").get_json()
        burn = _get(client, f"/api/budget/burn-rate/{project.id}").get_json()
        return status["consumed_amount"], status["costs_not_counted"], burn["period_total"]

    mark, amount = "Amounts in other currencies are not included", "EUR 3,000.00"
    pages = {"/budget/dashboard": amount, f"/projects/{project.id}": amount, "/projects": mark}
    for url in pages:
        assert mark not in _get(client, url).get_data(as_text=True)
    assert used() == (3000.0, {}, 3000.0)

    form = {"name": "Acme", "default_hourly_rate": "50", "currency_code": "EUR", "billable": "on"}
    page = client.post(f"/clients/{project.client_id}/edit", data=form, follow_redirects=True).get_data(as_text=True)
    assert "The hours of 1 project are at the client&#39;s rate in EUR" in page
    for url, named in pages.items():
        html = _get(client, url).get_data(as_text=True)
        assert mark in html and named in html
    assert used() == (0.0, {"EUR": 3000.0}, 0.0)


def test_project_health_does_not_count_costs_twice(app, project):
    """The health panel adds costs itself: 6,000 + 5,000, as before."""
    _cost(project, "5000")
    assert ProjectHealthService.get_health(project)["budget"]["consumed"] == 11000.0
