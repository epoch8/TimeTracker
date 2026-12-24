"""What tracked hours are worth outside an invoice: in reports, budgets and forecasts.

The rate of an entry and the rounding are those of the invoice lines built from the same entries
(``app.utils.invoice_time_entry_items``), so a report and the invoice show the same amount.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from sqlalchemy.orm import joinedload

from app.models import Project, RateOverride, TimeEntry
from app.repositories import TimeEntryRepository
from app.utils.invoice_currency import round_money
from app.utils.invoice_time_entry_items import EntryRate, round_quantity

GROUP_BY = ("project", "user", "day")
# An entry is compared with every date on which a rate changes. With more periods than this between the
# dates, grouping by day costs less.
MAX_RATE_PERIODS = 100
# Projects with more periods than this in all are read one by one, each with its own dates only
MAX_SHARED_PERIODS = 10


class RateTable:
    """Hourly rates of many time entries from one query.

    Gives the same answer as ``resolve_entry_rate``: the person's override for the date, the
    project's override for the date, the project's rate, the client's rate; the client's rate for
    an entry logged on the client without a project.
    """

    def __init__(self, project_ids: Iterable[Optional[int]]):
        ids = sorted({pid for pid in project_ids if pid})
        self._overrides: Dict[Tuple[int, Optional[int]], List[RateOverride]] = defaultdict(list)
        if ids:
            for row in RateOverride.query.filter(RateOverride.project_id.in_(ids)).all():
                self._overrides[(row.project_id, row.user_id)].append(row)
        for rows in self._overrides.values():
            # Latest start first, open start last (``order_by(effective_from.desc().nullslast())``)
            rows.sort(key=lambda r: (r.effective_from is None, -(r.effective_from or date.min).toordinal(), r.id))

    def _override(self, project_id: int, user_id: Optional[int], on_date: Optional[date]) -> Optional[RateOverride]:
        for row in self._overrides.get((project_id, user_id), []):
            if on_date is None:
                return row
            if (row.effective_from is None or row.effective_from <= on_date) and (
                row.effective_to is None or row.effective_to >= on_date
            ):
                return row
        return None

    def period_starts(
        self, project_ids: Iterable[int], start: Optional[date] = None, end: Optional[date] = None
    ) -> List[date]:
        """First days of the periods from start to end without a change of a rate on the projects."""
        ids = set(project_ids)
        starts: Set[date] = set()
        for rows in (rows for (project_id, _user_id), rows in self._overrides.items() if project_id in ids):
            starts.update(row.effective_from for row in rows if row.effective_from)
            starts.update(
                row.effective_to + timedelta(days=1) for row in rows if row.effective_to and row.effective_to < date.max
            )
        first, last = start or date.min, end or date.max
        return [first, *sorted(day for day in starts if first < day <= last)]

    def __call__(self, entry: TimeEntry) -> EntryRate:
        """Rate of one time entry."""
        project = getattr(entry, "project", None)
        if project is None:
            # Logged on the client without a project: the client's rate
            return self._client_rate(getattr(entry, "client", None))
        return self.for_day(project, entry.user_id, entry.start_time.date() if entry.start_time else None)

    def for_day(self, project: Project, user_id: Optional[int], day: Optional[date]) -> EntryRate:
        """Rate of a person's hours on a project on one day."""
        if user_id is not None:
            row = self._override(project.id, user_id, day)
            if row is not None:
                return EntryRate(Decimal(row.hourly_rate), True)
        row = self._override(project.id, None, day)
        if row is not None:
            return EntryRate(Decimal(row.hourly_rate), True)
        if project.hourly_rate:
            return EntryRate(Decimal(project.hourly_rate), True)
        return self._client_rate(getattr(project, "client_obj", None))

    @staticmethod
    def _client_rate(client: Any) -> EntryRate:
        if client is not None and client.default_hourly_rate:
            return EntryRate(Decimal(client.default_hourly_rate), True)
        return EntryRate(Decimal("0"), False)


@dataclass
class HoursValue:
    """Hours of several entries and their amount, added up like invoice lines: hours rounded per entry."""

    hours: Decimal = Decimal("0")
    amount: Decimal = Decimal("0")

    def add(self, entry: TimeEntry, rates: RateTable) -> None:
        """Count one more entry."""
        hours = round_quantity(Decimal(entry.duration_seconds or 0) / 3600)
        self.hours += hours
        self.amount += hours * rates(entry).rate

    @property
    def rate(self) -> Decimal:
        """Rate per hour; the average when the entries have different rates, 0 without hours."""
        return round_money(self.amount / self.hours) if self.hours else Decimal("0")


def total_shown(values: Dict[int, HoursValue], hidden: Set[int]) -> Optional[float]:
    """Total of a report from the values by project, rounded once; None when all of the projects are ``hidden``."""
    shown = [value.amount for project_id, value in values.items() if project_id not in hidden]
    return float(round_money(sum(shown, Decimal("0")))) if shown or not hidden else None


def billable_hours_amount(
    project_ids: Iterable[int],
    start: Optional[date] = None,
    end: Optional[date] = None,
    group_by: str = "project",
) -> Dict[Any, Decimal]:
    """Amount of the finished billable hours of projects, not rounded, per ``project``, ``user`` or ``day``.

    ``start`` and ``end`` are the first and the last day counted. Keys are project ids, user ids or
    dates; a key without billable hours is absent. The database adds up the hours, so the number of
    queries does not depend on the number of entries. ``Project.billable`` is left to the caller.
    """
    if group_by not in GROUP_BY:
        raise ValueError(f"group_by must be one of {GROUP_BY}")
    amounts: Dict[Any, Decimal] = defaultdict(Decimal)
    for project, user_id, day, hours, rate in _hours_by_rate(set(project_ids), start, end, by_day=group_by == "day"):
        key = {"project": project.id, "user": user_id, "day": day}[group_by]
        amounts[key] += hours * rate.rate
    return dict(amounts)


def _hours_by_rate(
    ids: Set[int],
    start: Optional[date] = None,
    end: Optional[date] = None,
    by_day: bool = False,
    user_id: Optional[int] = None,
    billable_only: bool = True,
) -> Iterator[Tuple[Project, int, date, Decimal, EntryRate]]:
    """Finished hours added up as far as they have one rate: project, person, a day, hours and rate."""
    if not ids:
        return
    rates = RateTable(ids)
    parts = [ids]
    if not by_day and len(rates.period_starts(ids, start, end)) > MAX_SHARED_PERIODS:
        dated = {project_id for project_id in ids if len(rates.period_starts([project_id], start, end)) > 1}
        parts = [ids - dated, *({project_id} for project_id in dated)]
    rows: List[Tuple[int, int, date, int]] = []
    for part in filter(None, parts):
        starts = rates.period_starts(part, start, end)
        periods = None if by_day or len(starts) > MAX_RATE_PERIODS else starts
        rows += TimeEntryRepository().get_hours_by_period(part, periods, start, end, user_id, billable_only)
    if not rows:
        return

    projects = {p.id: p for p in Project.query.options(joinedload(Project.client_obj)).filter(Project.id.in_(ids))}
    for project_id, person_id, day, hundredths in rows:
        project = projects[project_id]
        yield project, person_id, day, Decimal(hundredths) / 100, rates.for_day(project, person_id, day)
