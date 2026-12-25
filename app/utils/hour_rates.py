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
from app.utils.invoice_currency import currency_totals_json, round_money, sum_by_currency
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
                return EntryRate(Decimal(row.hourly_rate), True, project.effective_currency)
        row = self._override(project.id, None, day)
        if row is not None:
            return EntryRate(Decimal(row.hourly_rate), True, project.effective_currency)
        if project.hourly_rate:
            return EntryRate(Decimal(project.hourly_rate), True, project.effective_currency)
        return self._client_rate(getattr(project, "client_obj", None))

    @staticmethod
    def _client_rate(client: Any) -> EntryRate:
        if client is not None and client.default_hourly_rate:
            return EntryRate(Decimal(client.default_hourly_rate), True, client.currency_code)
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


@dataclass
class HoursOfDay(HoursValue):
    """Hours on a project on one day at rates in one currency: what a report converts at one exchange rate."""

    project_id: Optional[int] = None
    currency_code: str = ""
    day: Optional[date] = None


def value_by_day(entries: Iterable[TimeEntry], rates: RateTable, currency: str) -> List[HoursOfDay]:
    """Add up what the hours of entries are worth by project, currency and day.

    A client's rate without a currency is in the one of the project, or in ``currency`` if that has none either.
    """
    days: Dict[Tuple[Optional[int], str, date], HoursOfDay] = {}
    for entry in entries:
        code = rates(entry).currency or (entry.project and entry.project.effective_currency) or currency
        key = (entry.project_id, code, entry.start_time.date())
        if key not in days:
            days[key] = HoursOfDay(project_id=key[0], currency_code=key[1], day=key[2])
        days[key].add(entry, rates)
    return list(days.values())


def hours_by_day(entries: Iterable[TimeEntry], rates: RateTable, currency: str) -> List[HoursOfDay]:
    """``value_by_day`` of the billable hours of projects."""
    billable = [entry for entry in entries if entry.project and entry.billable and entry.project.billable]
    return value_by_day(billable, rates, currency)


def amounts_json(rows: Iterable[HoursOfDay], name: str, hidden: Set[int]) -> Dict[str, Any]:
    """What hours are worth for a JSON answer: ``currency_totals_json`` with the amount under ``name``, rounded once.

    The amounts of the ``hidden`` projects are left out; when there is no other, the amount is None and not 0.
    """
    shown = [row for row in rows if row.project_id not in hidden]
    sums = sum_by_currency(shown, {name: lambda row: row.amount})
    totals = currency_totals_json({code: {name: round_money(row[name])} for code, row in sums.items()}, [name])
    return totals if shown or not hidden else {**totals, name: None}


def average_rates(rows: Iterable[HoursOfDay]) -> Dict[Optional[int], Tuple[float, str]]:
    """``{project id: (average rate per hour, currency)}``, without the projects with rates in several currencies."""
    totals: Dict[Optional[int], Dict[str, HoursValue]] = defaultdict(lambda: defaultdict(HoursValue))
    for row in rows:
        total = totals[row.project_id][row.currency_code]
        total.hours += row.hours
        total.amount += row.amount
    single = {project_id: codes for project_id, codes in totals.items() if len(codes) == 1}
    return {
        project_id: (float(total.rate), code) for project_id, codes in single.items() for code, total in codes.items()
    }


def total_shown(values: Dict[int, HoursValue], hidden: Set[int]) -> Optional[float]:
    """Total of a report from the values by project, rounded once; None when all of the projects are ``hidden``."""
    shown = [value.amount for project_id, value in values.items() if project_id not in hidden]
    return float(round_money(sum(shown, Decimal("0")))) if shown or not hidden else None


def _in_budget_currency(project: Project, rate: EntryRate) -> bool:
    """Whether the rate is in the currency of the project; a rate without a currency is taken as such."""
    return rate.currency is None or rate.currency == project.effective_currency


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
    Hours at a client's rate in another currency than the project's count as 0 (``hours_in_other_currency``).
    """
    if group_by not in GROUP_BY:
        raise ValueError(f"group_by must be one of {GROUP_BY}")
    amounts: Dict[Any, Decimal] = defaultdict(Decimal)
    for project, user_id, day, hours, rate in _hours_by_rate(set(project_ids), start, end, by_day=group_by == "day"):
        key = {"project": project.id, "user": user_id, "day": day}[group_by]
        amounts[key] += hours * rate.rate if _in_budget_currency(project, rate) else Decimal("0")
    return dict(amounts)


def hours_by_currency(
    project_ids: Iterable[int],
    currency: str,
    start: Optional[date] = None,
    end: Optional[date] = None,
    user_id: Optional[int] = None,
    billable_only: bool = True,
) -> List[HoursOfDay]:
    """What finished hours on projects are worth, one row (without a day) per project and currency.

    The amounts and the ``currency`` are those of ``hours_by_day``, but the database adds up the hours, as for
    ``billable_hours_amount``. ``user_id`` is the only person counted. ``Project.billable`` is left to the caller.
    """
    totals: Dict[Tuple[int, str], HoursOfDay] = {}
    for project, _person_id, _day, hours, rate in _hours_by_rate(
        set(project_ids), start, end, user_id=user_id, billable_only=billable_only
    ):
        code = rate.currency or project.effective_currency or currency
        total = totals.setdefault((project.id, code), HoursOfDay(project_id=project.id, currency_code=code))
        total.hours += hours
        total.amount += hours * rate.rate
    return list(totals.values())


def hours_in_other_currency(projects: Iterable[Project]) -> Dict[int, Dict[str, Decimal]]:
    """Amounts that ``billable_hours_amount`` leaves out: ``{project id: {currency code: amount}}``, not rounded.

    Only a client's rate can be in another currency than the project, so nothing is read unless the two
    currencies are filled in and differ.
    """
    ids = {
        project.id
        for project in projects
        if project.currency_code
        and project.client_obj.currency_code not in (None, project.currency_code)
        and project.client_obj.default_hourly_rate
        and not project.hourly_rate
    }
    amounts: Dict[int, Dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for project, _user_id, _day, hours, rate in _hours_by_rate(ids):
        if rate.currency and not _in_budget_currency(project, rate):
            amounts[project.id][rate.currency] += hours * rate.rate
    return {project_id: dict(by_currency) for project_id, by_currency in amounts.items()}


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
