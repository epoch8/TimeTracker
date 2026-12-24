"""Price of tracked hours outside an invoice: same rates and same rounding as the invoice lines."""

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest
from factories import ClientFactory, ProjectFactory, TimeEntryFactory, UserFactory

from app import db
from app.models import RateOverride
from app.utils.hour_rates import HoursValue, RateTable, billable_hours_amount
from app.utils.invoice_time_entry_items import HOURS_LAYOUTS, LAYOUT_NONE, build_time_entry_lines, resolve_entry_rate

pytestmark = [pytest.mark.unit, pytest.mark.utils]

MORNING = time(9)


def _entry(user, day, seconds=3600, project=None, at=MORNING, **fields):
    start = datetime.combine(day, at)
    return TimeEntryFactory(
        user_fk=user,
        project_fk=project,
        project_id=project.id if project else None,
        start_time=start,
        end_time=start + timedelta(seconds=seconds),
        duration_seconds=seconds,
        **fields,
    )


def _rate(project, rate, user=None, since=None, until=None):
    db.session.add(
        RateOverride(
            project_id=project.id,
            user_id=user.id if user else None,
            hourly_rate=Decimal(rate),
            effective_from=since,
            effective_to=until,
        )
    )


@pytest.fixture
def team(app):
    """Ivan and Anna on a project at 100; Anna's own rate is 60, and 80 from March 16th."""
    ivan, anna = UserFactory(username="ivan"), UserFactory(username="anna")
    acme = ClientFactory(name="Acme", default_hourly_rate=Decimal("40"))
    site = ProjectFactory(name="Site", client_id=acme.id, hourly_rate=Decimal("100"))
    _rate(site, "60", anna, until=date(2026, 3, 15))
    _rate(site, "80", anna, since=date(2026, 3, 16))
    db.session.commit()
    return ivan, anna, acme, site


def test_table_gives_the_invoice_rate_in_every_case(team):
    ivan, anna, acme, site = team
    dated = ProjectFactory(name="Dated", client_id=acme.id, hourly_rate=Decimal("100"))
    _rate(dated, "110", since=date(2026, 3, 10), until=date(2026, 3, 20))
    client_rate = ProjectFactory(name="Client rate", client_id=acme.id, hourly_rate=None)
    free = ClientFactory(name="Free", default_hourly_rate=None)
    no_rate = ProjectFactory(name="No rate", client_id=free.id, hourly_rate=None)
    expected = [
        (_entry(anna, date(2026, 3, 15), project=site), "60", True),  # own rate, last day
        (_entry(anna, date(2026, 3, 16), project=site), "80", True),  # own rate, first day of the next
        (_entry(ivan, date(2026, 3, 16), project=site), "100", True),  # the project's rate
        (_entry(ivan, date(2026, 3, 10), project=dated), "110", True),  # the project's rate for the date
        (_entry(ivan, date(2026, 3, 21), project=dated), "100", True),  # after it ended
        (_entry(ivan, date(2026, 3, 16), project=client_rate), "40", True),
        (_entry(ivan, date(2026, 3, 16), client_id=acme.id), "40", True),  # no project
        (_entry(ivan, date(2026, 3, 16), project=no_rate), "0", False),
    ]
    db.session.commit()

    table = RateTable([entry.project_id for entry, _rate_, _found in expected])
    for entry, rate, found in expected:
        assert (table(entry).rate, table(entry).found) == (Decimal(rate), found), entry
        assert table(entry) == resolve_entry_rate(entry), entry


@pytest.mark.parametrize("extra_rates", [0, 90, 120])
def test_dated_rates_change_on_the_right_day(team, extra_rates):
    """Rates that start, end, leave a gap or end on the last possible date; also with very many of them."""
    ivan, anna, _acme, site = team
    first = date(2026, 3, 1)
    _rate(site, "70", ivan, since=date(2026, 3, 10), until=date(2026, 3, 12))
    _rate(site, "90", ivan, since=date(2026, 3, 20), until=date.max)
    _rate(site, "110", since=date(2026, 3, 5), until=date(2026, 3, 25))
    other = UserFactory(username="other")
    for number in range(extra_rates):
        day = first + timedelta(days=100 + number)
        _rate(site, "55", other, since=day, until=day)
    entries = []
    for number in range(31):
        day = first + timedelta(days=number)
        entries += [_entry(ivan, day, project=site, at=at) for at in (time.min, MORNING, time.max)]
        entries.append(_entry(anna, day, project=site))
    db.session.commit()

    for start, end in ((None, None), (date(2026, 3, 10), date(2026, 3, 20))):
        by_user, by_day = defaultdict(Decimal), defaultdict(Decimal)
        for entry in entries:
            day = entry.start_time.date()
            if start is None or start <= day <= end:
                by_user[entry.user_id] += resolve_entry_rate(entry).rate
                by_day[day] += resolve_entry_rate(entry).rate
        assert billable_hours_amount([site.id], start, end, group_by="user") == by_user
        assert billable_hours_amount([site.id], start, end, group_by="day") == by_day
        assert billable_hours_amount([site.id], start, end) == {site.id: sum(by_user.values())}


@pytest.mark.parametrize("same_dates", [True, False])
def test_many_projects_with_dated_rates(team, same_dates):
    """Each entry is compared with the dates of its own project only, unless the projects have few dates in all."""
    ivan, _anna, _acme, site = team
    expected = {}
    for number in range(20):
        project = ProjectFactory(name=f"Site {number}", client_id=site.client_id, hourly_rate=Decimal("100"))
        change = date(2026, 3, 5) + timedelta(days=0 if same_dates else number)
        if number < 15:  # the other five have no dates
            _rate(project, "50", ivan, until=change - timedelta(days=1))
            _rate(project, "70", ivan, since=change)
        for day in (change - timedelta(days=1), change):
            _entry(ivan, day, project=project)
        expected[project.id] = Decimal(50 + 70 if number < 15 else 200)
    db.session.commit()

    assert billable_hours_amount(expected) == expected


def test_amount_equals_the_invoice_lines_to_the_cent(team):
    """Odd durations and rates: each entry's hours are rounded first, the money once at the end."""
    ivan, anna, _acme, site = team
    site.hourly_rate = Decimal("33.35")
    _rate(site, "50.55", anna, since=date(2026, 4, 1))
    entries = []
    # 54 s and 162 s are exactly half a hundredth of an hour; 17 s rounds to nothing
    for number, seconds in enumerate((17, 18, 54, 162, 1000, 1200, 1201, 1800, 5000, 12345)):
        for person in (ivan, anna):
            entries.append(_entry(person, date(2026, 4, 1) + timedelta(days=number % 3), seconds, project=site))
    # Neither of these is on an invoice
    _entry(ivan, date(2026, 4, 1), project=site, billable=False)
    TimeEntryFactory(user_fk=ivan, project_fk=site, start_time=datetime(2026, 4, 1, 12), end_time=None)
    db.session.commit()

    rates = RateTable([site.id])
    value = HoursValue()
    assert value.rate == 0  # no hours yet
    for entry in entries:
        value.add(entry, rates)
    for layout in HOURS_LAYOUTS:
        if layout == LAYOUT_NONE:
            continue
        lines = build_time_entry_lines(None, entries, layout=layout)
        net = sum((item.line_net for item in lines.items), Decimal("0"))
        assert billable_hours_amount([site.id])[site.id] == net, layout
        assert value.amount == net, layout
