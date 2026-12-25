"""
Client Report Service

Builds client-visible report data from what the portal route passes and client-scoped queries.
All data respects client visibility boundaries (client_id, project_ids, open sections).
"""

from datetime import timedelta
from typing import Any, Dict, List, Optional

from app.models import Invoice, Project, Task
from app.models.client import Client
from app.repositories import InvoiceRepository
from app.services.client_time_service import ClientTimeService
from app.utils.invoice_currency import single_currency_totals, sum_by_currency
from app.utils.timezone import now_in_app_timezone


def build_report_data(
    client: Client,
    portal_data: Dict[str, Any],
    date_range_days: Optional[int] = 30,
) -> Dict[str, Any]:
    """
    Build first-version report data for the client portal.

    ``portal_data`` has only what is open for the client: ``projects``, ``invoices`` and ``hours``
    (a ``ClientTimeService``). What is missing there is None or empty in the report.
    """
    projects = portal_data.get("projects") or []
    invoices = portal_data.get("invoices")
    hours: Optional[ClientTimeService] = portal_data.get("hours")
    report: Dict[str, Any] = {
        "total_hours": None,
        "project_hours": [],
        "invoice_summary": None if invoices is None else summarize_invoices(invoices),
        # Task/status summary (tasks under client's projects)
        "task_summary": _task_summary_for_projects([p.id for p in projects]),
        "time_by_date": [],
        "recent_entries": [],
    }
    if hours is not None:
        report["total_hours"] = hours.totals()[1]
        report["project_hours"] = _hours_of_projects(hours, projects)
        if hours.view != "summary":
            if date_range_days:
                report["time_by_date"] = hours.by_day(now_in_app_timezone().date() - timedelta(days=date_range_days))
            report["recent_entries"] = hours.rows(20, date_from=now_in_app_timezone().date() - timedelta(days=30))
    return report


def summarize_invoices(invoices: List[Invoice]) -> Dict[str, Any]:
    """Total, paid, unpaid and overdue amounts of the invoices, in each currency separately."""
    owed = InvoiceRepository().get_amounts_owed(invoices)
    amounts = {
        "total": lambda inv: inv.total_amount,
        "paid": lambda inv: inv.amount_paid,
        "unpaid": lambda inv: owed.get(inv.id, 0),
        "overdue": lambda inv: owed.get(inv.id, 0) if inv.is_overdue else 0,
    }
    by_currency = sum_by_currency(invoices, amounts)
    currency = "EUR"
    if by_currency:
        currency = next(iter(by_currency)) if len(by_currency) == 1 else None
    return {
        # One number each only while all amounts are in one currency, else None (see by_currency)
        **single_currency_totals(by_currency, amounts),
        "currency": currency,
        "by_currency": by_currency,
    }


def _hours_of_projects(hours: ClientTimeService, projects: List[Project]) -> List[Dict[str, Any]]:
    """Hours of each project, then the projects without hours. Estimates and budgets only with all tracked time."""
    rows = hours.by_project()
    with_hours = {row["project_id"] for row in rows}
    rows += [
        {"project_id": p.id, "name": p.name, "hours": 0.0, "billable_hours": 0.0, "entries": 0}
        for p in projects
        if p.id not in with_hours
    ]
    known = {p.id: p for p in projects}
    for row in rows:
        project = known.get(row["project_id"])
        row["status"] = project.status if project else None
        if project and hours.view == "all":
            row["estimated_hours"], row["budget_amount"] = project.estimated_hours, project.budget_amount
            row["budget_currency"] = project.budget_currency()
    return rows


def _task_summary_for_projects(project_ids: List[int]) -> Dict[str, Any]:
    """Task counts by status for the given project IDs. Returns totals and per-project if small set."""
    if not project_ids:
        return {"by_status": {}, "total": 0, "by_project": []}
    tasks = Task.query.filter(Task.project_id.in_(project_ids)).all()
    by_status: Dict[str, int] = {}
    by_project: Dict[int, Dict[str, int]] = {}
    for t in tasks:
        status = t.status or "todo"
        by_status[status] = by_status.get(status, 0) + 1
        if t.project_id not in by_project:
            by_project[t.project_id] = {}
        by_project[t.project_id][status] = by_project[t.project_id].get(status, 0) + 1
    by_project_list = [{"project_id": pid, "by_status": by_project[pid]} for pid in sorted(by_project.keys())]
    return {"by_status": by_status, "total": len(tasks), "by_project": by_project_list}
