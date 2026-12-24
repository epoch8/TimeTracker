"""Reports and budgets count hours at the rates an invoice uses.

Worked example, project "Site" at 100 an hour, everything in the week of 8 June 2026:

    Ivan  10 h x 100    1,000
    Anna   5 h x  60      300   (her own rate on the project)
                        -----
                        1,300   the invoice; 1,500 with everybody at 100
"""

import csv
import io
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest
from factories import ClientFactory, ProjectFactory, TimeEntryFactory, UserFactory
from openpyxl import load_workbook
from sqlalchemy import event

from app import db
from app.models import ApiToken, BudgetAlert, Invoice, Permission, RateOverride, Role, TimeEntry, UserClient
from app.services import InvoiceService, ReportingService
from app.services.llm_service import LLMService
from app.services.project_health_service import ProjectHealthService
from app.utils.budget_forecasting import (
    analyze_cost_trends,
    analyze_resource_allocation,
    calculate_burn_rate,
    check_budget_alerts,
)
from app.utils.data_export import _export_user_projects
from app.utils.scheduled_tasks import check_project_budget_alerts

pytestmark = [pytest.mark.unit, pytest.mark.routes]

PERIOD = {"start_date": "2026-06-01", "end_date": "2026-06-30"}
START, END = datetime(2026, 6, 1), datetime(2026, 6, 30, 23, 59, 59)
MONDAY = date(2026, 6, 8)
TUESDAY = MONDAY + timedelta(days=1)
PROJECT_EXCEL = "/reports/project/export/excel"


@pytest.fixture(autouse=True)
def midday(app, time_freezer):
    time_freezer("2026-06-15 12:00:00")


def _log(user, project, day, hours=0, seconds=0):
    start = datetime.combine(day, time(8))
    seconds = seconds or hours * 3600
    return TimeEntryFactory(
        user_fk=user,
        project_fk=project,
        start_time=start,
        end_time=start + timedelta(seconds=seconds),
        duration_seconds=seconds,
    )


def _rate(project, user, rate, since=None):
    db.session.add(
        RateOverride(
            project_id=project.id, user_id=user.id if user else None, hourly_rate=Decimal(rate), effective_from=since
        )
    )
    db.session.commit()


@pytest.fixture
def team(app):
    """Ivan 10 h and Anna 2 h and 3 h on "Site" at 100, budget 1,400; nobody has a rate of their own yet."""
    ivan, anna = UserFactory(username="ivan"), UserFactory(username="anna")
    acme = ClientFactory(name="Acme", default_hourly_rate=None)
    site = ProjectFactory(name="Site", client_id=acme.id, hourly_rate=Decimal("100"), budget_amount=Decimal("1400"))
    _log(ivan, site, MONDAY, 10)
    _log(anna, site, MONDAY, 2)
    _log(anna, site, TUESDAY, 3)
    db.session.commit()
    return ivan, anna, site


def _get(client, url, status=200, **query):
    response = client.get(url, query_string=query)
    assert response.status_code == status, response.get_data(as_text=True)[:500]
    return response


def _page(client, url, **query):
    return _get(client, url, **query).get_data(as_text=True)


def _sheet(client, url):
    book = load_workbook(io.BytesIO(_get(client, url, **PERIOD).data))
    return [row for row in book.active.iter_rows(min_row=4, values_only=True) if row[0]]


def _project_report(user, can_view_all=True):
    return ReportingService().get_project_report_data(START, END, current_user_id=user.id, can_view_all=can_view_all)


def _count_queries(call, *texts):
    seen = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if any(text in statement for text in texts):
            seen.append(statement)

    db.session.expire_all()
    event.listen(db.engine, "before_cursor_execute", count)
    try:
        call()
    finally:
        event.remove(db.engine, "before_cursor_execute", count)
    return len(seen)


def _every_amount(client, admin, site):
    """The value of the project's hours on every page that shows one."""
    report = _project_report(admin)
    team_costs = analyze_resource_allocation(site.id, 30)
    health = ProjectHealthService.get_health(site)
    return {
        "project report": report["projects_data"][0]["billable_amount"],
        "project report, total": report["summary"]["total_billable_amount"],
        "project report, value": report["summary"]["total_project_value"],
        "project report, Excel": _sheet(client, PROJECT_EXCEL)[0][5],
        "budget used": site.budget_consumed_amount,
        "project's cost of hours": site.estimated_cost,
        "client's cost of hours": site.client_obj.estimated_total_cost,
        "burn rate": calculate_burn_rate(site.id, 30)["period_total"],
        "team costs": team_costs["total_cost"],
        "cost trend": sum(period["cost"] for period in analyze_cost_trends(site.id, 30, "week")["periods"]),
        "project health": health["budget"]["consumed"],
        "weekly spend": sum(week["amount"] for week in health["weekly_spend"]),
    }


@pytest.mark.parametrize(
    "annas_rates, total, average, alert",
    [
        ([], 1500.0, 100.0, "over_budget"),
        ([("60", None)], 1300.0, 86.67, "warning_80"),
        ([("60", None), ("80", TUESDAY)], 1360.0, 90.67, "warning_80"),  # raised on Tuesday: 2 h x 60 + 3 h x 80
    ],
)
def test_amount_is_the_same_everywhere(
    admin_authenticated_client, admin_user, team, annas_rates, total, average, alert
):
    ivan, anna, site = team
    for rate, since in annas_rates:
        _rate(site, anna, rate, since)
    amounts = _every_amount(admin_authenticated_client, admin_user, site)
    assert amounts == dict.fromkeys(amounts, total)
    costs = {row["user_id"]: row["cost"] for row in analyze_resource_allocation(site.id, 30)["users"]}
    assert costs == {ivan.id: 1000.0, anna.id: total - 1000}
    assert _sheet(admin_authenticated_client, PROJECT_EXCEL)[0][4] == average
    assert (alert, total) in [(row["type"], row["consumed_amount"]) for row in check_budget_alerts(site.id)]


def test_reports_equal_the_invoice_to_the_cent(admin_authenticated_client, admin_user, team):
    ivan, anna, site = team
    site.hourly_rate = Decimal("33.35")
    _rate(site, anna, "50.55")
    for number, seconds in enumerate((54, 162, 1000, 1200, 1201, 1800, 5000)):
        _log((ivan, anna)[number % 2], site, MONDAY + timedelta(days=number), seconds=seconds)
    db.session.commit()
    amounts = _every_amount(admin_authenticated_client, admin_user, site)

    result = InvoiceService().create_client_unbilled_invoice(site.client_id, admin_user.id)
    assert result["success"], result
    db.session.expire_all()  # read the amounts as the database stored them
    subtotal = float(db.session.get(Invoice, result["invoice_id"]).subtotal)
    assert subtotal > 0
    assert amounts == dict.fromkeys(amounts, pytest.approx(subtotal, abs=0.001))


def test_total_is_rounded_once_everywhere(admin_authenticated_client, admin_user):
    """Three projects with 0.10 h at 33.35 are 3.335 each, shown as 3.34; together 10.005, so 10.01 and not 10.02."""
    http, ivan = admin_authenticated_client, UserFactory(username="ivan")
    owner = ClientFactory(name="Acme")
    for _number in range(3):
        project = ProjectFactory(client_id=owner.id, hourly_rate=Decimal("33.35"), budget_amount=Decimal("100"))
        _log(ivan, project, MONDAY, seconds=360)
    db.session.commit()

    report = _project_report(admin_user)
    budgets = _get(http, "/api/budget/summary").get_json()
    projects = _sheet(http, PROJECT_EXCEL)
    for rows in (
        [row["billable_amount"] for row in report["projects_data"]],
        [row["consumed_amount"] for row in budgets["projects"]],
        [row[5] for row in projects[:3]],
    ):
        assert rows == [3.34] * 3
    totals = {
        "project report": report["summary"]["total_billable_amount"],
        "project report, value": report["summary"]["total_project_value"],
        "project report, Excel": projects[-1][5],
        "budgets": budgets["total_consumed"],
    }
    assert totals == dict.fromkeys(totals, 10.01)
    assert _page(http, "/projects").count("3.34 / 100.00") == 3


def test_non_billable_project_has_no_amount(admin_user, team):
    _ivan, anna, site = team
    _rate(site, anna, "60")
    site.billable = False
    db.session.commit()
    row = _project_report(admin_user)["projects_data"][0]
    assert (row["total_hours"], row["billable_amount"]) == (15.0, 0.0)
    assert site.estimated_cost == site.client_obj.estimated_total_cost == 0.0


def test_project_data_and_list_add_up_the_hours_once(admin_authenticated_client, team):
    """The amount appears in several fields and twice on the list page; its query runs once."""
    http = admin_authenticated_client
    _ivan, anna, site = team
    _rate(site, anna, "60")
    _open_project(anna, site.client_id)
    hours = "sum((time_entries.duration_seconds +"  # rounded per entry
    assert site.to_dict()["budget_consumed_amount"] == site.to_dict()["estimated_cost"] == 1300.0
    assert _count_queries(site.to_dict, hours) == 1
    assert _count_queries(lambda: _get(http, "/projects"), hours) == 1
    assert _count_queries(lambda: _get(http, f"/projects/{site.id}"), hours) == 1


@pytest.mark.parametrize("url", ["/reports/project", PROJECT_EXCEL])
def test_queries_do_not_grow_with_the_number_of_entries(admin_authenticated_client, team, url):
    ivan, anna, site = team
    _rate(site, anna, "60")

    def read():
        _get(admin_authenticated_client, url, **PERIOD)

    tables = ("rate_overrides", "FROM projects", "FROM clients")
    read()  # the first request after the login reads more
    few = _count_queries(read, *tables)
    for number in range(40):
        _log((ivan, anna)[number % 2], site, MONDAY + timedelta(days=number % 7), 1)
    db.session.commit()
    assert _count_queries(read, *tables) <= few  # a query per entry would add 40


# ----------------------------------------------------------------------
# Who sees the amounts
# ----------------------------------------------------------------------
BUDGET_ADDRESSES = [
    "/api/budget/status/{}",
    "/api/budget/burn-rate/{}",
    "/api/budget/completion-estimate/{}",
    "/api/budget/cost-trends/{}",
    "/api/budget/resource-allocation/{}",
]
BUDGET_PAGE = "/budget/project/{}"
NOTE = "Some amounts are not shown"
CAN_OPEN, CANNOT_OPEN = ("owner", "partner"), ("worker", "accountant", "outsider")


def _make(user, who, site):
    """Give the logged in user a position towards the project "Site".

    ``owner`` created it and ``partner`` is a subcontractor of its client: both may open it. ``worker``,
    ``accountant`` (sees everybody's entries) and ``outsider`` (subcontractor of nobody) may not.
    """
    if who == "owner":
        site.created_by = user.id
    elif who == "accountant":
        role = Role(name="everybody's entries")
        db.session.add(role)
        role.permissions.append(Permission.query.filter_by(name="view_all_time_entries").one())
        user.roles.append(role)
    elif who in ("partner", "outsider"):
        user.roles = [Role.query.filter_by(name="subcontractor").one()]
        if who == "partner":
            db.session.add(UserClient(user_id=user.id, client_id=site.client_id))
    db.session.commit()


@pytest.fixture
def site(user, team):
    """The project "Site" with a personal rate of Anna's; the logged in user has 1 h on it, so it is worth 1,400."""
    _ivan, anna, project = team
    _rate(project, anna, "60")
    _log(user, project, MONDAY, 1)
    db.session.commit()
    return project


def _open_project(user, client_id):
    """A second project at 10 an hour, where nobody has a rate of their own; 2 h of the user on it: 20."""
    depot = ProjectFactory(name="Depot", client_id=client_id, hourly_rate=Decimal("10"), budget_amount=Decimal("1000"))
    _log(user, depot, MONDAY, 2)
    db.session.commit()
    return depot


def _alert(project, consumed):
    return BudgetAlert.create_alert(project.id, "warning_80", 90, 1400, consumed)


@pytest.mark.parametrize("who", CAN_OPEN + CANNOT_OPEN + ("owner without hours",))
def test_budget_pages_follow_access_to_the_rates(authenticated_client, user, site, who):
    """Access to the rates is not enough either: the budget is for those who logged time on the project."""
    if who == "owner without hours":
        TimeEntry.query.filter_by(user_id=user.id).delete()
    _make(user, who.split()[0], site)
    allowed = who in CAN_OPEN
    _get(authenticated_client, f"/projects/{site.id}/rates", status=403 if who in CANNOT_OPEN else 200)
    for address in BUDGET_ADDRESSES:
        response = _get(authenticated_client, address.format(site.id), status=200 if allowed else 403)
        assert allowed or response.get_json() == {"error": "Access denied"}
    page = _get(authenticated_client, BUDGET_PAGE.format(site.id), status=200 if allowed else 302)
    assert allowed or page.location.endswith("/budget/dashboard")


@pytest.mark.parametrize("who", ("partner", "accountant"))
def test_budget_totals_and_alerts_leave_a_closed_project_out(authenticated_client, user, site, who):
    """The totals are then those of the other project alone, so nothing is found by subtracting it."""
    http, allowed = authenticated_client, who in CAN_OPEN
    _make(user, who, site)
    depot = _open_project(user, site.client_id)
    alerts = {"Site": _alert(site, 1400).id, "Depot": _alert(depot, 20).id}
    visible = {"Site", "Depot"} if allowed else {"Depot"}

    summary = _get(http, "/api/budget/summary").get_json()
    assert {row["project_name"] for row in summary["projects"]} == visible
    assert summary["total_projects"] == summary["alert_stats"]["total_alerts"] == len(visible)
    assert (summary["total_budget"], summary["total_consumed"]) == ((2400.0, 1420.0) if allowed else (1000.0, 20.0))
    assert (BUDGET_PAGE.format(site.id) in _page(http, "/budget/dashboard")) == allowed
    listed = _get(http, "/api/budget/alerts").get_json()["alerts"]
    assert {alert["id"] for alert in listed} == {alerts[name] for name in visible}
    assert _get(http, "/api/budget/alerts", project_id=site.id).get_json()["count"] == int(allowed)

    assert http.post(f"/api/budget/alerts/{alerts['Site']}/acknowledge").status_code == (200 if allowed else 403)
    assert db.session.get(BudgetAlert, alerts["Site"]).is_acknowledged == allowed


@pytest.mark.parametrize("who", ("partner", "accountant"))
def test_alerts_of_the_api_follow_the_same_rule(client_with_token, user, site, who):
    _make(user, who, site)
    ApiToken.query.filter_by(user_id=user.id).one().scopes = "read:budget_alerts,write:budget_alerts"
    depot = _open_project(user, site.client_id)
    alerts = {"Site": _alert(site, 1400).id, "Depot": _alert(depot, 20).id}
    allowed = who in CAN_OPEN
    visible = {"Site", "Depot"} if allowed else {"Depot"}

    data = _get(client_with_token, "/api/v1/budget-alerts").get_json()
    assert {alert["id"] for alert in data["alerts"]} == {alerts[name] for name in visible}
    assert data["pagination"]["total"] == len(visible)
    response = client_with_token.post(f"/api/v1/budget-alerts/{alerts['Site']}/ack")
    assert response.status_code == (200 if allowed else 403)
    assert db.session.get(BudgetAlert, alerts["Site"]).is_acknowledged == allowed


@pytest.mark.parametrize("who", CANNOT_OPEN)
def test_reports_show_the_hours_without_rates_and_amounts(authenticated_client, user, site, who):
    """The closed project keeps its hours; no total contains its amount: they equal the other project's 20."""
    http, everybody = authenticated_client, who == "accountant"
    _make(user, who, site)
    _open_project(user, site.client_id)
    hours = 16.0 if everybody else 1.0

    data = _project_report(user, can_view_all=everybody)
    rows = {row["name"]: row for row in data["projects_data"]}
    assert rows["Site"]["total_hours"] == rows["Site"]["billable_hours"] == hours
    assert rows["Site"]["hourly_rate"] is rows["Site"]["billable_amount"] is rows["Site"]["total_value"] is None
    assert rows["Depot"]["billable_amount"] == rows["Depot"]["total_value"] == 20.0
    assert data["summary"]["total_billable_amount"] == data["summary"]["total_project_value"] == 20.0
    assert NOTE in _page(http, "/reports/project", **PERIOD)

    rows = {row[0]: row for row in _sheet(http, PROJECT_EXCEL)}
    assert rows["Site"][2:6] == (hours, hours, None, None) and rows["Site"][7] is None
    assert (rows["Depot"][4:6], rows["TOTALS"][5]) == ((10, 20), 20)


def test_total_is_empty_when_all_of_it_is_hidden(authenticated_client, site):
    """Not 0.00, which would read as work worth nothing."""
    assert ">0.00<" not in _page(authenticated_client, "/reports/project", **PERIOD)
    rows = {row[0]: row for row in _sheet(authenticated_client, PROJECT_EXCEL)}
    assert (rows["TOTALS"][2], rows["TOTALS"][5]) == (1, None)
    assert [text for text in rows if text.startswith(NOTE)]


@pytest.mark.parametrize(
    "who, personal, own, everybodys", [("worker", False, 80.0, 1280.0), ("owner", True, 100.0, 1400.0)]
)
def test_amounts_are_shown_when_they_give_no_rate_away(
    authenticated_client, user, site, who, personal, own, everybodys
):
    """To everybody while nobody has a personal rate, a rate of the project for all (80) is none; else to the owner."""
    http = authenticated_client
    _make(user, who, site)
    if not personal:
        RateOverride.query.delete()
        _rate(site, None, "80")
    for address in BUDGET_ADDRESSES:
        _get(http, address.format(site.id))
    assert _get(http, "/api/budget/summary").get_json()["total_consumed"] == everybodys
    row = _project_report(user, can_view_all=False)["projects_data"][0]
    assert (row["total_hours"], row["billable_amount"]) == (1.0, own)
    assert _sheet(http, PROJECT_EXCEL)[0][5] == own
    assert NOTE not in _page(http, "/reports/project", **PERIOD)


@pytest.mark.parametrize("who, sent", [("owner", 1), ("outsider", 0)])
def test_budget_notification_needs_an_owner_who_may_see_the_rates(user, site, monkeypatch, who, sent):
    """It carries the amount, and somebody who created the project may have lost it with a new role."""
    _make(user, who, site)
    site.created_by = user.id
    db.session.commit()
    calls = []
    monkeypatch.setattr("app.utils.workflow_bridge.fire_budget_threshold_workflow", lambda *args: calls.append(args))
    assert check_project_budget_alerts() == 1
    assert len(calls) == sent


@pytest.mark.parametrize("personal", [True, False])
def test_client_page_hides_the_cost_with_a_personal_rate(authenticated_client, user, site, personal):
    """Somebody may edit the client without access to all of its projects."""
    for name in ("view_all_clients", "edit_clients"):
        user.roles[0].permissions.append(Permission.query.filter_by(name=name).one())
    if not personal:
        RateOverride.query.delete()
    db.session.commit()
    page = _page(authenticated_client, f"/clients/{site.client_id}/edit")
    assert ("1400.00" in page, "1600.00" in page) == (False, not personal)


@pytest.mark.parametrize("who, shown", [("owner", True), ("worker", False)])
def test_own_data_leaves_the_rate_of_a_closed_project_out(authenticated_client, user, site, who, shown):
    """Neither the payroll export, also with an open project in the same week, nor a copy of one's data has it."""
    _make(user, who, site)
    _open_project(user, site.client_id)
    (week,) = csv.DictReader(io.StringIO(_page(authenticated_client, "/workforce/reports/payroll.csv", **PERIOD)))
    assert (week["hours"], week["rate"] != "", week["amount"] != "") == ("3.0", shown, shown)

    exported = {row["name"]: row for row in _export_user_projects(user)}
    helper = {row["name"]: row for row in LLMService().build_context(user)["projects"]}
    assert exported["Depot"]["hourly_rate"] == 10 and helper["Depot"]["budget_amount"] == 1000
    hidden = (exported["Site"]["hourly_rate"], exported["Site"]["budget_amount"], helper["Site"]["budget_amount"])
    assert [value is not None for value in hidden] == [shown] * 3
