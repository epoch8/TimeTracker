"""Hours that a client sees in the portal. The pages and the report read them only here.

The portal API does too, except for all tracked time, where it keeps its own list.
"""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from flask_sqlalchemy.pagination import Pagination
from sqlalchemy import and_, case, extract, false, func, null
from sqlalchemy.orm import Query, joinedload

from app import db
from app.models import Client, Invoice, InvoiceTimeLink, Project, TimeEntry
from app.services.client_visibility import portal_sections, time_view, visible_invoices

ROWS_PER_PAGE = 50


@dataclass(frozen=True)
class TimeRow:
    """A row of hours: one entry, or a month of a project in the summary. What the client may not see is None."""

    day: date  # the first of the month in the summary
    hours: float
    project_id: Optional[int]
    project_name: Optional[str]
    entry_id: Optional[int] = None
    user_name: Optional[str] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    notes: Optional[str] = None
    invoice_id: Optional[int] = None
    invoice_number: Optional[str] = None


class ClientTimeService:
    """Hours of one client in the view chosen for it, see ``client_visibility.time_view``.

    ``all`` is the tracked time of the client's active projects. ``summary`` and ``detailed`` are the hours on the
    lines of the issued invoices of this client, whoever the project belongs to now; ``summary`` tells them by month
    and project only, also when it is asked for a shorter period. Any other view has no hours.
    """

    def __init__(self, client: Client) -> None:
        self.client = client
        self.view = time_view(client)
        self._billed = None
        self._hours = TimeEntry.duration_seconds / 3600.0
        if self.view in ("summary", "detailed"):
            # An entry is on one line at most. Hours covered by a prepaid plan are on none. Each entry is rounded as
            # in the quantity of its line (``InvoiceTimeService.tracked_quantity``), so the sums are the same. The tiny
            # addition is for SQLite: its newer versions round some halves down, 0.015 to 0.01
            hours = func.round(InvoiceTimeLink.hours + Decimal("0.00001"), 2, type_=InvoiceTimeLink.hours.type)
            self._billed = (
                visible_invoices(client.id)
                .join(InvoiceTimeLink, InvoiceTimeLink.invoice_id == Invoice.id)
                .filter(InvoiceTimeLink.released_at.is_(None), InvoiceTimeLink.invoice_item_id.isnot(None))
                .with_entities(InvoiceTimeLink.time_entry_id, hours.label("hours"), InvoiceTimeLink.invoice_id)
                .subquery()
            )
            self._hours = self._billed.c.hours

    def period(self, date_from: Optional[date], date_to: Optional[date]) -> Tuple[Optional[date], Optional[date]]:
        """The period that is shown for the one asked for: whole months in the summary."""
        if self.view == "summary":
            date_from = date_from and date_from.replace(day=1)
            date_to = date_to and date_to.replace(day=monthrange(date_to.year, date_to.month)[1])
        return date_from, date_to

    def totals(self, **filters: Any) -> Tuple[int, float]:
        """Number of entries and their hours. The filters are ``project_id``, ``date_from`` and ``date_to``."""
        entries, hours = self._query(func.count(TimeEntry.id), func.sum(self._hours), **filters).one()
        return entries, _rounded(hours)

    def by_project(self) -> List[Dict[str, Any]]:
        """Hours, billable hours and number of entries of each project, the most recent work first."""
        billable = case((TimeEntry.billable.is_(True), self._hours), else_=0)
        query = self._query(
            Project.id, Project.name, func.sum(self._hours), func.sum(billable), func.count(TimeEntry.id)
        ).group_by(Project.id, Project.name)
        return [
            {
                "project_id": project_id,
                "name": name,
                "hours": _rounded(hours),
                "billable_hours": _rounded(billable_hours),
                "entries": entries,
            }
            for project_id, name, hours, billable_hours, entries in query.order_by(
                func.max(TimeEntry.start_time).desc(), Project.id
            )
        ]

    def by_day(self, since: date) -> List[Dict[str, Any]]:
        """Hours of each day, the latest first, at most 31 days; nothing in the summary."""
        if self.view == "summary":
            return []
        day = func.date(TimeEntry.start_time)
        query = self._query(day, func.sum(self._hours), date_from=since).group_by(day).order_by(day.desc())
        return [{"date": str(day), "hours": _rounded(hours)} for day, hours in query.limit(31)]

    def rows(self, limit: int, **filters: Any) -> List[TimeRow]:
        """The latest rows."""
        return self._to_rows(self._rows_query(**filters).limit(limit).all())

    def page(self, number: int, **filters: Any) -> Pagination:
        """A page of rows, the latest first."""
        page = self._rows_query(**filters).paginate(
            page=number, per_page=ROWS_PER_PAGE, max_per_page=ROWS_PER_PAGE, error_out=False
        )
        page.items = self._to_rows(page.items)
        return page

    def _query(
        self,
        *columns: Any,
        project_id: Optional[int] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
    ) -> Query:
        # A project is named only to its own client
        is_own = and_(Project.id == TimeEntry.project_id, Project.client_id == self.client.id)
        query = db.session.query(*columns).select_from(TimeEntry).outerjoin(Project, is_own)
        if self._billed is not None:
            query = query.join(self._billed, self._billed.c.time_entry_id == TimeEntry.id)
        elif self.view == "all":
            query = query.filter(Project.status == "active", TimeEntry.end_time.isnot(None))
        else:
            query = query.filter(false())
        date_from, date_to = self.period(date_from, date_to)
        if project_id:
            query = query.filter(Project.id == project_id)
        if date_from:
            query = query.filter(TimeEntry.start_time >= datetime.combine(date_from, time.min))
        if date_to:
            query = query.filter(TimeEntry.start_time <= datetime.combine(date_to, time.max))
        return query

    def _rows_query(self, **filters: Any) -> Query:
        if self.view == "summary":
            year, month = extract("year", TimeEntry.start_time), extract("month", TimeEntry.start_time)
            return (
                self._query(year, month, Project.id, Project.name, func.sum(self._hours), **filters)
                .group_by(year, month, Project.id, Project.name)
                .order_by(year.desc(), month.desc(), Project.name, Project.id)
            )
        invoice_id = null() if self._billed is None else self._billed.c.invoice_id
        return (
            self._query(TimeEntry, Project.name, self._hours, invoice_id, **filters)
            .options(joinedload(TimeEntry.user))
            .order_by(TimeEntry.start_time.desc(), TimeEntry.id.desc())
        )

    def _to_rows(self, records: List[Any]) -> List[TimeRow]:
        if self.view == "summary":
            return [
                TimeRow(date(int(year), int(month), 1), _rounded(hours), project_id, name)
                for year, month, project_id, name, hours in records
            ]
        numbers = self._invoice_numbers({record[3] for record in records if record[3]})
        rows = []
        for entry, project_name, hours, invoice_id in records:
            is_billed = self._billed is not None
            rows.append(
                TimeRow(
                    day=entry.start_time.date(),
                    hours=_rounded(hours),
                    project_id=entry.project_id if project_name is not None else None,
                    project_name=project_name,
                    entry_id=entry.id,
                    user_name=entry.user.display_name if entry.user else None,
                    start_time=None if is_billed else entry.start_time,
                    end_time=None if is_billed else entry.end_time,
                    notes=entry.notes if is_billed else None,
                    invoice_id=invoice_id if invoice_id in numbers else None,
                    invoice_number=numbers.get(invoice_id),
                )
            )
        return rows

    def _invoice_numbers(self, invoice_ids: set) -> Dict[int, str]:
        if not invoice_ids or "invoices" not in portal_sections(self.client):
            return {}
        invoices = visible_invoices(self.client.id).filter(Invoice.id.in_(invoice_ids))
        return {invoice.id: invoice.display_number for invoice in invoices}


def _rounded(hours: Any) -> float:
    return round(float(hours or 0), 2)
