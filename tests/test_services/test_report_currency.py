"""One total of a report in a chosen currency: every document is converted at the exchange rate of its own day.

Rates of the examples: 1 USD = 2.5857 GEL and 1 EUR = 1.07081 USD on Friday, 1 USD = 2.7000 GEL a week earlier.
"""

import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from html import unescape
from io import BytesIO
from types import SimpleNamespace

import pytest
from factories import ClientFactory, InvoiceFactory, PaymentFactory, ProjectFactory, TimeEntryFactory, UserFactory
from openpyxl import load_workbook
from sqlalchemy import event

from app import db
from app.integrations import frankfurter
from app.models import ExchangeRate, ProjectCost, RateOverride, Settings
from app.services.currency_service import CurrencyService
from app.utils.cache import get_cache
from app.utils.invoice_currency import sum_in_currency

pytestmark = [pytest.mark.integration, pytest.mark.invoices]

TODAY, FRIDAY = date(2026, 12, 22), date(2026, 12, 18)
WEEK = timedelta(days=7)
EARLIER = FRIDAY - WEEK


@pytest.fixture(autouse=True)
def tuesday(app, time_freezer):
    """Today is Tuesday, 22 December 2026, and the default currency is USD."""
    time_freezer("2026-12-22 12:00:00")
    get_cache().clear()
    Settings.get_settings().currency = "USD"
    db.session.commit()


def _enter(base, rate, quote, day):
    assert CurrencyService.save_manual_rate(base, quote, day, rate, confirmed=True)["success"]
    db.session.commit()


@pytest.fixture
def rates(tuesday):
    """The rates of the examples, entered by hand"""
    _enter("USD", "2.7000", "GEL", EARLIER)
    _enter("USD", "2.5857", "GEL", FRIDAY)
    _enter("USD", "2.5000", "GEL", TODAY)
    _enter("EUR", "1.07081", "USD", FRIDAY)


@pytest.fixture
def bank(tuesday, monkeypatch):
    """The source of the rates, stubbed: like the real one, it starts a period with the last rate before it."""
    settings = Settings.get_settings()
    settings.exchange_rate_provider, settings.exchange_rate_pivot = "NBG", "GEL"
    db.session.commit()
    fake = SimpleNamespace(asked=[], published={"USD": {FRIDAY: 2.5857}})

    def get(url, params=None, **options):
        base, quote = params["base"], params["quotes"]
        fake.asked.append(f"{base}/{quote}")
        known = fake.published[quote if base == "GEL" else base]
        start, end = date.fromisoformat(params["from"]), date.fromisoformat(params["to"])
        first = max((day for day in known if day < start), default=start)
        numbers = {day: known[day] if quote == "GEL" else round(1 / known[day], 5) for day in sorted(known)}
        rows = [
            {"date": day.isoformat(), "base": base, "quote": quote, "rate": rate}
            for day, rate in numbers.items()
            if first <= day <= end
        ]
        return SimpleNamespace(status_code=200, json=lambda **kwargs: rows)

    monkeypatch.setattr(frankfurter.requests, "get", get)
    return fake


def _total(documents, currency=None):
    """The total of documents given as (amount, currency, day)"""
    rows = [SimpleNamespace(amount=Decimal(amount), currency_code=code, day=day) for amount, code, day in documents]
    total = sum_in_currency(rows, {"amount": lambda row: row.amount}, lambda row: row.day, currency)
    return total.currency, total.amounts and total.amounts["amount"], total.missing


ONE_OF_EACH = [("1000", "USD", FRIDAY), ("1000", "EUR", FRIDAY), ("2585.70", "GEL", FRIDAY)]


@pytest.mark.parametrize(
    "documents, currency, expected",
    [
        # At the rate of Friday both would be 2044.20
        ([("2585.70", "GEL", FRIDAY), ("2700.00", "GEL", EARLIER)], "USD", ("USD", "2000.00")),
        (ONE_OF_EACH, "USD", ("USD", "3070.81")),
        (ONE_OF_EACH[::2], "gel", ("GEL", "5171.40")),
        # The rate of a day to come is not known yet: the one of today
        ([("250", "GEL", TODAY + WEEK)], "USD", ("USD", "100.00")),
        # Rounded one by one, as they would be listed: 0.39 three times
        ([("1", "GEL", FRIDAY)] * 3, "USD", ("USD", "1.17")),
        # Not a currency, or nothing chosen: the default one
        (ONE_OF_EACH, "UDS", ("USD", "3070.81")),
        (ONE_OF_EACH, None, ("USD", "3070.81")),
        # All in one currency: that one
        (ONE_OF_EACH[1:2], None, ("EUR", "1000")),
    ],
    ids=["own day", "three currencies", "chosen", "future", "rounding", "not a currency", "default", "one currency"],
)
def test_each_document_is_converted_at_the_rate_of_its_own_day(rates, documents, currency, expected):
    nothing = ("0", "CHF", FRIDAY)  # an empty draft needs no rate
    code, amount = expected
    assert _total([nothing, *documents], currency) == (code, Decimal(amount), [])


def test_without_one_rate_there_is_no_total(rates):
    """Neither a zero nor the amounts one to one: the total is absent and the missing days are named"""
    before = EARLIER - WEEK
    documents = [*ONE_OF_EACH, ("10", "GEL", before), ("20", "GEL", before), ("5", "CHF", FRIDAY)]
    assert _total(documents, "USD") == ("USD", None, [("CHF", FRIDAY), ("GEL", before)])


@pytest.mark.parametrize(
    "code, rate, first, later",
    [
        ("EUR", 2.7, ["EUR/GEL", "USD/GEL"], ["EUR/GEL"]),
        # Banks publish the direction with the larger number: found out once, then known from the saved rates
        ("JPY", 0.016, ["GEL/JPY", "JPY/GEL", "USD/GEL"], ["GEL/JPY"]),
    ],
)
def test_bank_is_asked_once_for_a_whole_period(bank, code, rate, first, later):
    """The rates are the same as for each day on its own, and they are kept: the next opening asks nothing"""
    days = [FRIDAY - timedelta(days=number) for number in range(60)]
    workdays = [day for day in days if day.weekday() < 5]
    bank.published = {
        known: {day: number * (1 + day.day / 1000) for day in workdays}
        for known, number in (("USD", 2.5), (code, rate))
    }
    _enter(code, "2", "USD", days[3])
    documents = [("100", currency, day) for day in days for currency in (code, "GEL")]

    total = _total(documents, "USD")

    assert total[2] == [] and sorted(bank.asked) == first
    # All but the one of the day with an entered rate
    assert ExchangeRate.query.filter_by(source="NBG").count() == 2 * 60 - 1
    get_cache().clear()
    assert _total(documents, "USD") == total
    each = [CurrencyService.convert(Decimal(amount), currency, "USD", day) for amount, currency, day in documents]
    assert sum(each) == total[1]
    assert len(bank.asked) == len(first)

    # A rate that another bank published before this one was chosen is replaced
    ExchangeRate.query.filter_by(source="NBG", date=days[1]).update({"source": "ECB"})
    db.session.commit()
    assert _total(documents, "USD") == total
    assert ExchangeRate.query.filter_by(source="ECB").count() == 0

    asked = len(bank.asked)
    bank.published[code][days[-1] - WEEK] = rate
    _enter("USD", "2.5", "GEL", days[-1] - WEEK)
    assert _total([("100", code, days[-1] - WEEK), *documents], "USD")[2] == []
    assert bank.asked[asked:] == later


def test_rate_that_the_bank_may_still_replace_is_not_kept(bank):
    """Mondays are days off of this bank: the rate of Friday applies, but it may still publish one"""
    bank.published["USD"][EARLIER] = 2.7
    assert _total([("258.57", "GEL", TODAY - timedelta(days=1))], "USD") == ("USD", Decimal("100.00"), [])
    assert ExchangeRate.query.count() == 0


# ----------------------------------------------------------------------
# Pages and Excel
# ----------------------------------------------------------------------
@pytest.fixture
def add(user, project):
    """Add an invoice of the logged in user with a completed payment of the whole amount on the same day"""
    # Reports has the payments of the projects that a person works on
    _work(user, project, FRIDAY, billable=False)

    def add_documents(amount, currency, day, owner=user, **payment):
        invoice = InvoiceFactory(
            project_id=project.id,
            client_id=project.client_id,
            created_by=owner.id,
            currency_code=currency,
            issue_date=day,
        )
        invoice.subtotal = invoice.total_amount = invoice.amount_paid = Decimal(amount)
        invoice.status = "sent"
        values = {"invoice_id": invoice.id, "currency": currency, "payment_date": day, **payment}
        PaymentFactory(amount=Decimal(amount), net_amount=Decimal(amount), received_by=owner.id, **values)
        db.session.commit()

    return add_documents


def _work(user, project, day, minutes=60, **values):
    """Add work, one hour if not said otherwise"""
    start = datetime.combine(day, time(8))
    times = {"start_time": start, "end_time": start + timedelta(minutes=minutes), "duration_seconds": minutes * 60}
    TimeEntryFactory(user_fk=user, project_fk=project, **times, **values)
    db.session.commit()


def _project(owner, currency, rate):
    client = ClientFactory()
    return ProjectFactory(client_id=client.id, created_by=owner.id, currency_code=currency, hourly_rate=Decimal(rate))


def _page(client, url):
    response = client.get(url)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    return html, re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _excel(client, url):
    response = client.get(url)
    assert response.status_code == 200
    return {row[0].value: row[1] for row in load_workbook(BytesIO(response.data)).active.iter_rows() if row[0].value}


PAGES = ["/invoices", "/payments", "/reports", "/reports/project"]


@pytest.fixture
def two_weeks(rates, add, user):
    """2585.70 GEL on Friday, 2700.00 GEL a week earlier and 1000 USD: 3000 USD, as documents and as hours"""
    for amount, currency, day in (("2585.70", "GEL", FRIDAY), ("2700.00", "GEL", EARLIER), ("1000", "USD", FRIDAY)):
        add(amount, currency, day)
        _work(user, _project(user, currency, amount), day)


@pytest.mark.parametrize(
    "page, label, shown",
    [
        ("/invoices", "Total Invoiced", "Total Invoiced {} GEL 5285.70 USD 1000.00"),
        ("/payments", "Total Amount", "Total Amount {} GEL 5285.70 USD 1000.00"),
        ("/reports", None, "{} GEL 5285.70 USD 1000.00 Total Payments"),
        ("/reports/project", "Total Billable Amount", "Total Billable Amount {} GEL 5285.70 USD 1000.00"),
    ],
)
@pytest.mark.parametrize("currency, total", [("USD", 3000), ("CHF", None)])
def test_page_and_excel_show_the_same_total(authenticated_client, two_weeks, page, label, shown, currency, total):
    """Next to the total are the sums it was made of. Without a rate for one of the days there is no total"""
    html, text = _page(authenticated_client, f"{page}?currency={currency}")
    assert f'<option value="{currency}" selected>' in html
    in_one = f"{currency} {total}.00 converted at exchange rates" if total else ""
    assert shown.format(in_one).replace("  ", " ") in text
    assert (f"No total in {currency}" in text) == (total is None)
    if label:
        export = re.search(rf'{page}/export/excel\?[^"]*currency={currency}', html).group()
        cell = _excel(authenticated_client, export.replace("&amp;", "&"))[f"{label} in {currency}:"]
        assert cell.value == total if total else "GEL 2026-12-11" in cell.value
        assert cell.font.bold and cell.parent.column_dimensions["A"].width > len(f"{label} in {currency}:")


@pytest.mark.parametrize("url", PAGES)
def test_only_an_offered_currency_gets_to_the_page(authenticated_client, two_weeks, url):
    """A code that the page does not offer counts as no choice: the total is in the default currency"""
    html, _text = _page(authenticated_client, f"{url}?currency=XAU")
    assert '<option value="USD" selected>' in html
    # Each page of the site has its own address in <meta property="og:url">
    html = unescape(re.sub(r"<meta[^>]*>", "", html))
    assert "XAU" not in html and "currency=" not in html and 'name="currency" value=' not in html


@pytest.mark.parametrize(
    "url, filter_field, headers",
    [
        ("/payments?status=completed&currency=GEL", '<option value="completed" selected>', {}),
        ("/invoices?search=INV-&currency=GEL", 'id="invoices-filter-search" value="INV-"', {}),
        # The filters of this page load the table only
        ("/invoices?search=INV-&currency=GEL", None, {"X-Requested-With": "XMLHttpRequest"}),
    ],
    ids=["payments", "invoices", "table of invoices"],
)
def test_filters_and_currency_keep_each_other(
    authenticated_client, two_weeks, project, user, url, filter_field, headers
):
    page, filtered = url.split("&")[0].split("?")
    if page == "/invoices":
        InvoiceFactory.create_batch(50, project_id=project.id, client_id=project.client_id, created_by=user.id)
        db.session.commit()
    html = unescape(authenticated_client.get(url, headers=headers).get_data(as_text=True))
    assert re.search(rf'{page}/export/excel\?[^"]*currency=GEL', html)
    if page == "/invoices":
        assert re.search(r'href="/invoices\?(?=[^"]*page=2)(?=[^"]*search=INV-)[^"]*currency=GEL', html)
    if filter_field:
        name, value = filtered.split("=")
        assert filter_field in html
        assert f'<input type="hidden" name="{name}" value="{value}">' in html
        assert '<input type="hidden" name="currency" value="GEL"' in html


@pytest.mark.parametrize("who, sees_all", [("authenticated_client", False), ("admin_authenticated_client", True)])
def test_missing_rates_are_only_those_of_the_shown_rows(request, rates, add, admin_user, who, sees_all):
    """Another person's invoice is neither in the total nor among the missing rates. Who may enter a rate has a link"""
    add("10", "GEL", EARLIER - WEEK)
    add("1", "USD", FRIDAY)
    add("20", "CHF", FRIDAY, owner=admin_user)
    html, text = _page(request.getfixturevalue(who), "/invoices")
    assert "No total in USD" in text and "GEL 2026-12-04" in text
    assert ("CHF 2026-12-18" in text) == sees_all
    assert ("/admin/exchange-rates?base_code=GEL&amp;quote_code=USD&amp;date=2026-12-04" in html) == sees_all


def _reads_of_rates(client, url):
    """Open a page and return how many times it reads the saved rates"""
    seen = []

    def note(conn, cursor, statement, parameters, context, executemany):
        seen.append("FROM exchange_rates" in statement)

    event.listen(db.engine, "before_cursor_execute", note)
    try:
        _page(client, url)
    finally:
        event.remove(db.engine, "before_cursor_execute", note)
    return sum(seen)


@pytest.mark.parametrize("url", PAGES)
def test_one_currency_looks_as_before_and_needs_no_rate(authenticated_client, bank, add, user, url):
    add("100", "EUR", FRIDAY)
    _work(user, _project(user, "EUR", "100"), FRIDAY)
    assert (_reads_of_rates(authenticated_client, url), bank.asked) == (0, [])
    html, text = _page(authenticated_client, url)
    assert "100.00" in text and "Total in" not in text and 'name="currency"' not in html
    if url in ("/payments", "/reports"):
        assert "€100.00" in text  # not in the default currency, USD


@pytest.mark.parametrize("url", PAGES)
def test_saved_rates_are_read_once_for_all_documents(authenticated_client, bank, add, user, url):
    """With many documents and days a page asks neither the database nor the bank for each of them"""
    days = [FRIDAY - timedelta(days=number) for number in range(20)]
    bank.published = {"USD": {day: 2.5 for day in days}}
    projects = [_project(user, currency, "10") for currency in ("GEL", "USD")]
    for number in range(40):
        add("10", ("GEL", "USD")[number % 2], days[number // 2])
        _work(user, projects[number % 2], days[number // 2])
    assert "No total" not in _page(authenticated_client, url)[1]  # the first opening saves the rates
    assert (_reads_of_rates(authenticated_client, url), len(bank.asked)) == (1, 1)


def test_hours_of_a_closed_project_are_not_in_the_total(authenticated_client, rates, user):
    """Its rates are hidden, so neither its amount nor its currency or days may be found out from the total"""
    owner = UserFactory(username="owner")
    for creator, currency, rate, day in (
        (user, "USD", "100", FRIDAY),
        (user, "GEL", "258.57", FRIDAY),
        (owner, "GEL", "777", FRIDAY),
        (owner, "CHF", "888", EARLIER),
    ):
        project = _project(creator, currency, rate)
        db.session.add(RateOverride(project_id=project.id, user_id=owner.id, hourly_rate=Decimal("50")))
        _work(user, project, day)
    html, text = _page(authenticated_client, "/reports/project")
    assert "USD 200.00 converted at exchange rates GEL 258.57 USD 100.00" in text
    assert "CHF 2026" not in text and "CHF 888" not in text and "GEL 777" not in text
    excel = _excel(authenticated_client, "/reports/project/export/excel")
    assert (excel["Total Billable Amount in USD:"].value, "No total" in text) == (200, False)


@pytest.mark.parametrize("currency, code", [("GEL", "GEL "), ("USD", "")])
def test_report_in_one_currency_names_it_unless_it_is_the_default(authenticated_client, rates, user, currency, code):
    """One currency needs no total. A project without billable hours is shown the same way as the others"""
    for billable, day in ((True, FRIDAY), (False, EARLIER)):
        _work(user, _project(user, currency, "100"), day, billable=billable)
    _html, text = _page(authenticated_client, "/reports/project")
    assert f"1.00 1.00 {code}100.00" in text and f"1.00 0.00 {code}0.00" in text and "Total in" not in text


def test_client_rate_without_a_currency_is_in_the_currency_of_the_project(authenticated_client, rates, user):
    """Not in the default one: the 100 of the client are EUR, which makes 107.08 USD"""
    in_euro, in_two = _project(user, "EUR", "0"), _project(user, "USD", "0")
    in_euro.client_obj.default_hourly_rate = Decimal("100")
    _work(user, in_euro, FRIDAY)
    # The rate of the other client has a currency, so this project has hours in two
    in_two.client_obj.default_hourly_rate, in_two.client_obj.currency_code = Decimal("270"), "GEL"
    db.session.add(RateOverride(project_id=in_two.id, hourly_rate=Decimal("50.50"), effective_from=FRIDAY))
    _work(user, in_two, EARLIER)
    _work(user, in_two, FRIDAY, minutes=15)

    _html, text = _page(authenticated_client, "/reports/project")
    # 12.625 is rounded half up, on the page as in Excel
    assert "USD 219.71 converted at exchange rates EUR 100.00 GEL 270.00 USD 12.63" in text
    excel = _excel(authenticated_client, "/reports/project/export/excel")
    assert excel["Total Billable Amount in USD:"].value == 219.71
    assert excel["Total Billable Amount:"].value == 12.63  # the last of the rows by currency
    assert not [label for label in excel if "you do not have access" in label]


def test_costs_in_different_currencies_are_not_added_up(admin_authenticated_client, rates, project, user):
    for amount, currency, day in (("2585.70", "GEL", FRIDAY), ("2700.00", "GEL", EARLIER), ("1000", "EUR", FRIDAY)):
        billable = currency == "GEL"
        db.session.add(
            ProjectCost(project.id, user.id, "Trip", "travel", amount, day, billable=billable, currency_code=currency)
        )
    db.session.commit()

    def costs(**query):
        data = admin_authenticated_client.get(f"/api/projects/{project.id}/costs", query_string=query).get_json()
        assert len(data.pop("costs")) == data.pop("count")
        return data

    assert costs() == {
        "total_costs": None,
        "billable_costs": None,
        "by_currency": {
            "EUR": {"total_costs": 1000, "billable_costs": 0},
            "GEL": {"total_costs": 5285.7, "billable_costs": 5285.7},
        },
        "total_currency": "USD",
        "total": {"total_costs": 3070.81, "billable_costs": 2000},
        "missing_rates": [],
    }
    without_rates = costs(currency="CHF")
    assert (without_rates["total"], len(without_rates["missing_rates"])) == (None, 3)
    assert without_rates["missing_rates"][0] == {"currency": "EUR", "date": "2026-12-18"}
    one_currency = costs(end_date="2026-12-11")
    assert (one_currency["total_costs"], one_currency["total_currency"]) == (2700, "GEL")
