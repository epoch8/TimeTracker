"""Tests for MetricsService and the analytics dashboard/forecast endpoints.

Covers the profitability + forecasting code added in the analytics dashboard
feature, including the admin-only guard on the org-forecast endpoint.
"""

import pytest

pytestmark = [pytest.mark.integration]

from datetime import date, datetime, timedelta
from decimal import Decimal

from factories import ExpenseFactory, InvoiceFactory, PaymentFactory, ProjectFactory

from app import db
from app.models import ProjectCost, Settings, TimeEntry
from app.services.metrics_service import MetricsService

# ---------------------------------------------------------------------------
# linear_forecast_with_bands (pure function)
# ---------------------------------------------------------------------------


def test_forecast_empty_series_returns_zeros():
    fc, lo, hi = MetricsService.linear_forecast_with_bands([], forecast_days=5)
    assert fc == [0.0] * 5
    assert lo == [0.0] * 5
    assert hi == [0.0] * 5


def test_forecast_single_value_uses_flat_bands():
    fc, lo, hi = MetricsService.linear_forecast_with_bands([10.0], forecast_days=3)
    assert fc == [10.0] * 3
    assert lo == [pytest.approx(8.5)] * 3
    assert hi == [pytest.approx(11.5)] * 3


def test_forecast_trend_is_increasing_and_bands_ordered():
    fc, lo, hi = MetricsService.linear_forecast_with_bands([1, 2, 3, 4, 5], forecast_days=3)
    assert len(fc) == len(lo) == len(hi) == 3
    # Upward trend should keep climbing past the last observed value (5)
    assert fc[0] > 5
    assert fc[-1] > fc[0]
    # Confidence bands must bracket the central forecast
    for low, mid, high in zip(lo, fc, hi):
        assert low <= mid <= high


def test_forecast_never_returns_negative_values():
    fc, lo, _ = MetricsService.linear_forecast_with_bands([5, 4, 3, 2, 1], forecast_days=10)
    assert all(v >= 0 for v in fc)
    assert all(v >= 0 for v in lo)


# ---------------------------------------------------------------------------
# DB-backed metrics
# ---------------------------------------------------------------------------


def _add_entry(user, project, *, seconds, billable, when):
    entry = TimeEntry(
        user_id=user.id,
        project_id=project.id,
        start_time=when,
        end_time=when + timedelta(seconds=seconds),
        billable=billable,
        duration_seconds=seconds,
    )
    db.session.add(entry)
    return entry


def test_profitability_computes_labor_cost_and_margin(app, user, project):
    start = date.today() - timedelta(days=7)
    end = date.today() + timedelta(days=1)
    # 1 billable hour at the project's 75.00/h rate, no revenue booked
    _add_entry(user, project, seconds=3600, billable=True, when=datetime.utcnow() - timedelta(days=1))
    db.session.commit()

    rows = MetricsService().profitability_by_project(start, end, is_admin=True)
    row = next(r for r in rows if r["project_id"] == project.id)
    assert row["labor_cost"] == pytest.approx(75.0)
    assert row["revenue"] == 0.0
    assert row["margin"] == pytest.approx(-75.0)


@pytest.fixture
def project_of_1000(user, project):
    """10 billable hours at 100.00 in a USD installation"""
    Settings.get_settings().currency = "USD"
    project.hourly_rate = Decimal("100.00")
    _add_entry(user, project, seconds=36000, billable=True, when=datetime.utcnow() - timedelta(days=1))
    db.session.commit()
    return project


def _receive(user, project, amount, currency, status="completed", own_code=True):
    invoice = InvoiceFactory(
        project_id=project.id, client_id=project.client_id, created_by=user.id, currency_code=currency
    )
    PaymentFactory(
        invoice_id=invoice.id,
        amount=Decimal(amount),
        currency=currency if own_code else None,
        status=status,
        received_by=None,
    )
    db.session.commit()


def _profits():
    return MetricsService().profitability_by_project(date.today() - timedelta(days=7), date.today() + timedelta(days=1))


def _profit(project):
    return next(row for row in _profits() if row["project_id"] == project.id)


@pytest.mark.parametrize("own_code", [True, False])
def test_project_margin_other_currency(app, user, project_of_1000, own_code):
    """Hours worth USD 1,000 paid with GEL 2,585.70: the profit is unknown, not 1,585.70"""
    _receive(user, project_of_1000, "2585.70", "GEL", own_code=own_code)
    row = _profit(project_of_1000)
    assert (row["revenue"], row["margin"], row["margin_percent"]) == (None, None, None)
    assert row["by_currency"]["GEL"]["revenue"] == 2585.7
    assert (row["currency"], row["labor_cost"], row["total_cost"]) == ("USD", 1000, 1000)


def test_only_completed_payments_are_revenue(app, user, project_of_1000):
    for status in ("pending", "failed", "refunded"):
        _receive(user, project_of_1000, "500.00", "GEL", status=status)
    row = _profit(project_of_1000)
    assert (row["revenue"], row["margin"], row["by_currency"]) == (0, -1000, {})


def test_costs_in_another_currency_leave_the_margin_unknown(app, user, project_of_1000):
    _receive(user, project_of_1000, "3000.00", "USD")
    for currency, amount in (("USD", "40.00"), ("GEL", "270.00")):
        ExpenseFactory(user_fk=user, project_fk=project_of_1000, amount=Decimal(amount), currency_code=currency)
    cost = ProjectCost(project_of_1000.id, user.id, "Hosting", "services", Decimal("60.00"), date.today())
    cost.currency_code = "USD"
    db.session.add(cost)
    db.session.commit()
    row = _profit(project_of_1000)
    assert (row["revenue"], row["project_costs"]) == (3000, 60)
    assert (row["expenses"], row["total_cost"], row["margin"]) == (None, None, None)
    assert row["by_currency"] == {
        "GEL": {"revenue": 0, "expenses": 270, "project_costs": 0},
        "USD": {"revenue": 3000, "expenses": 40, "project_costs": 60},
    }

    loss = ProjectFactory(client_id=project_of_1000.client_id)
    ExpenseFactory(user_fk=user, project_fk=loss, amount=Decimal("5.00"), currency_code="USD")
    db.session.commit()
    assert [(row["project_id"], row["margin"]) for row in _profits()] == [(loss.id, -5), (project_of_1000.id, None)]


def test_org_utilization_forecast_ratio_and_shape(app, user, project):
    start = date.today() - timedelta(days=7)
    end = date.today()
    when = datetime.utcnow() - timedelta(days=1)
    _add_entry(user, project, seconds=3600, billable=True, when=when)
    _add_entry(user, project, seconds=3600, billable=False, when=when)
    db.session.commit()

    result = MetricsService().org_utilization_forecast(start, end, forecast_weeks=4)
    assert result["historical_billable_ratio"] == pytest.approx(0.5)
    assert len(result["projected_billable_hours_per_week"]) == 4
    assert all(v >= 0 for v in result["projected_billable_hours_per_week"])


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def test_profitability_endpoint_returns_projects(authenticated_client):
    r = authenticated_client.get("/api/analytics/profitability?days=30")
    assert r.status_code == 200
    data = r.get_json()
    assert "projects" in data
    assert "start_date" in data and "end_date" in data


def test_profitability_endpoint_rejects_bad_params(authenticated_client):
    r = authenticated_client.get("/api/analytics/profitability?days=notanumber")
    assert r.status_code == 400


def test_hours_forecast_endpoint_returns_data(authenticated_client):
    r = authenticated_client.get("/api/analytics/hours-forecast?days=30&forecast_days=7")
    assert r.status_code == 200


def test_org_forecast_forbidden_for_non_admin(authenticated_client):
    r = authenticated_client.get("/api/analytics/org-forecast")
    assert r.status_code == 403


def test_org_forecast_allowed_for_admin(admin_authenticated_client):
    r = admin_authenticated_client.get("/api/analytics/org-forecast?days=90&forecast_weeks=4")
    assert r.status_code == 200
    data = r.get_json()
    assert "projected_billable_hours_per_week" in data
