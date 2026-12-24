"""Work stays with the client it was made for: neither its project nor its task moves to another client."""

from datetime import date

import pytest
from factories import (
    ClientFactory,
    ExpenseFactory,
    InvoiceFactory,
    ProjectFactory,
    RecurringInvoiceFactory,
    TimeEntryFactory,
)

from app import db
from app.models import (
    Comment,
    Contact,
    ExtraGood,
    Mileage,
    PerDiem,
    Project,
    ProjectAttachment,
    ProjectCost,
    PurchaseOrder,
    RecurringProjectCost,
    Supplier,
    Task,
    TimeEntry,
)
from app.services import ProjectService

pytestmark = [pytest.mark.integration]

DAY = date(2026, 3, 2)
REFUSAL = "This project already has time entries, costs, purchase orders, invoices (recurring ones included)"
TASK_REFUSAL = "This task has time tracked for another client, so it cannot be moved to this project."


@pytest.fixture
def alfa(app):
    """The client the work is done for."""
    client = ClientFactory(name="Alfa")
    db.session.commit()
    return client


@pytest.fixture
def beta(app):
    """The other client."""
    client = ClientFactory(name="Beta")
    db.session.commit()
    return client


@pytest.fixture
def website(alfa, user):
    """An empty project of Alfa."""
    project = ProjectFactory(name="Website", client_id=alfa.id, created_by=user.id)
    db.session.commit()
    return project


@pytest.fixture
def campaign(beta):
    """An empty project of Beta."""
    project = ProjectFactory(name="Campaign", client_id=beta.id)
    db.session.commit()
    return project


def _time(project, user, **values):
    return TimeEntryFactory(user_fk=None, project_fk=None, user_id=user.id, project_id=project.id, **values)


def _invoice(project, user, status):
    invoice = InvoiceFactory(project_fk=None, project_id=project.id, client_id=project.client_id, created_by=user.id)
    invoice.status = status  # Invoice() ignores the status it is given
    return invoice


def _purchase_order(project, user):
    supplier = Supplier("SUP-1", "Supplier", user.id)
    db.session.add(supplier)
    db.session.flush()
    order = PurchaseOrder("PO-1", supplier.id, DAY, user.id)
    order.project_id = project.id
    return order


def _client_comment(project, user):
    contact = Contact(project.client_id, "Ada", "Example", user.id)
    db.session.add(contact)
    db.session.flush()
    return Comment("Looks good", client_contact_id=contact.id, project_id=project.id)


def _file(project, user, shared):
    return ProjectAttachment(project.id, "a.pdf", "a.pdf", "a.pdf", 10, user.id, is_visible_to_client=shared)


# What can be recorded on a project
RECORDS = {
    "time": _time,
    "non_billable_time": lambda p, u: _time(p, u, billable=False),
    "running_timer": lambda p, u: _time(p, u, end_time=None),
    "draft_invoice": lambda p, u: _invoice(p, u, "draft"),
    "cancelled_invoice": lambda p, u: _invoice(p, u, "cancelled"),
    "paused_recurring_invoice": lambda p, u: RecurringInvoiceFactory(
        project_fk=None, project_id=p.id, client_id=p.client_id, is_active=False, created_by=u.id
    ),
    "expense": lambda p, u: ExpenseFactory(user_id=u.id, project_id=p.id, client_id=p.client_id),
    "mileage": lambda p, u: Mileage(u.id, DAY, "Visit", "Berlin", "Bonn", 100, "0.30", project_id=p.id),
    "per_diem": lambda p, u: PerDiem(u.id, "Visit", DAY, DAY, "Germany", 28, 14, full_days=1, project_id=p.id),
    "cost": lambda p, u: ProjectCost(p.id, u.id, "Hosting", "services", 10, DAY),
    "recurring_cost": lambda p, u: RecurringProjectCost(p.id, u.id, "Hosting", "services", 10, "monthly", DAY),
    "good": lambda p, u: ExtraGood(name="License", unit_price=10, project_id=p.id, created_by=u.id),
    "purchase_order": _purchase_order,
    "shared_comment": lambda p, u: Comment("Hello", user_id=u.id, project_id=p.id, is_internal=False),
    "client_comment": _client_comment,
    "shared_file": lambda p, u: _file(p, u, shared=True),
    "internal_comment": lambda p, u: Comment("Note", user_id=u.id, project_id=p.id),
    "internal_file": lambda p, u: _file(p, u, shared=False),
}
INTERNAL = ["internal_comment", "internal_file"]


def _record(project, user, *kinds):
    for kind in kinds:
        db.session.add(RECORDS[kind](project, user))
    db.session.commit()


def _saved(project):
    """The name and client the project has in the database."""
    db.session.expire_all()
    saved = db.session.get(Project, project.id)
    return saved.name, saved.client_id


def _submit(http, project, **fields):
    """Save the edit form; ``client_id`` is left out unless given, as with a disabled field."""
    data = {"name": "Renamed", **fields}
    return http.post(f"/projects/{project.id}/edit", data=data, follow_redirects=True).get_data(as_text=True)


class TestProject:
    """Changing the client of a project."""

    @pytest.mark.parametrize(
        ("own", "neighbour"),
        [([], []), (INTERNAL, []), ([], ["time", "shared_comment", "shared_file"])],
        ids=["empty", "internal_notes", "work_on_another_project"],
    )
    def test_project_without_client_work_can_move(self, website, alfa, beta, user, own, neighbour):
        _record(website, user, *own)
        _record(ProjectFactory(name="Shop", client_id=alfa.id), user, *neighbour)

        result = ProjectService().update_project(website.id, user.id, name="Renamed", client_id=str(beta.id))

        assert result["success"] is True
        assert _saved(website) == ("Renamed", beta.id)

    @pytest.mark.parametrize("kind", [kind for kind in RECORDS if kind not in INTERNAL])
    def test_project_with_client_work_cannot_move(self, website, alfa, beta, user, kind):
        _record(website, user, kind)

        result = ProjectService().update_project(website.id, user.id, name="Renamed", client_id=beta.id)

        assert result["error"] == "client_change_blocked"
        assert _saved(website) == ("Website", alfa.id)

    @pytest.mark.parametrize("client_id", [None, "Beta", 999_999])
    def test_invalid_client_is_refused(self, website, alfa, user, client_id):
        result = ProjectService().update_project(website.id, user.id, name="Renamed", client_id=client_id)

        assert result["error"] == "invalid_client"
        assert _saved(website) == ("Website", alfa.id)

    def test_api_refuses_to_move_a_project_with_time(self, client_with_token, website, alfa, beta, user):
        _record(website, user, "time")

        response = client_with_token.put(
            f"/api/v1/projects/{website.id}", json={"name": "Renamed", "client_id": beta.id}
        )

        assert (response.status_code, response.get_json()["error_code"]) == (409, "client_change_blocked")
        assert REFUSAL in response.get_json()["message"]
        assert _saved(website) == ("Website", alfa.id)

    def test_form_refuses_to_move_a_project_with_time(self, admin_authenticated_client, website, alfa, beta, user):
        _record(website, user, "time")

        assert REFUSAL in _submit(admin_authenticated_client, website, client_id=beta.id)
        assert _saved(website) == ("Website", alfa.id)

    @pytest.mark.parametrize("locked", [False, True], ids=["any_client", "app_locked_to_beta"])
    def test_form_saves_the_other_fields(
        self, admin_authenticated_client, website, alfa, beta, user, monkeypatch, locked
    ):
        monkeypatch.setattr("app.utils.client_lock.get_locked_client_id", lambda: beta.id if locked else None)
        _record(website, user, "time")

        _submit(admin_authenticated_client, website)

        assert _saved(website) == ("Renamed", alfa.id)

    @pytest.mark.parametrize(("status", "billable"), [("active", True), ("inactive", False)])
    def test_client_field_is_disabled_with_the_reason(
        self, admin_authenticated_client, website, alfa, beta, user, status, billable
    ):
        """An inactive client is named too, and the page keeps its billable flag for the Billable box."""
        alfa.status = status
        alfa.billable = billable
        _record(website, user, "time")

        page = admin_authenticated_client.get(f"/projects/{website.id}/edit").get_data(as_text=True)

        field = page.split('id="client_id"')[1].split("</select>")[0]
        assert "disabled" in field.split(">")[0]
        assert "Alfa</option>" in field and "Beta" not in field
        assert f'data-billable="{str(billable).lower()}"' in field
        assert "so its client cannot be changed" in page.split('id="clientFixedHelp"')[1].split("</p>")[0]


class TestTask:
    """Moving a task takes its time entries along."""

    @pytest.fixture
    def design(self, website, user):
        """A task of the Website project."""
        task = Task(name="Design", project_id=website.id, created_by=user.id)
        db.session.add(task)
        db.session.commit()
        return task

    @staticmethod
    def _edit(http, task, project):
        data = {"name": "Renamed", "project_id": project.id, "priority": "medium"}
        return http.post(f"/tasks/{task.id}/edit", data=data, follow_redirects=True).get_data(as_text=True)

    @staticmethod
    def _state(task):
        """The name and project of the task, and the projects of its time entries."""
        db.session.expire_all()
        saved = db.session.get(Task, task.id)
        return saved.name, saved.project_id, [e.project_id for e in TimeEntry.query.filter_by(task_id=task.id)]

    @pytest.mark.parametrize("values", [{}, {"end_time": None}], ids=["time", "running_timer"])
    def test_task_with_time_cannot_move_to_another_client(
        self, admin_authenticated_client, design, website, campaign, user, values
    ):
        _time(website, user, task_id=design.id, **values)
        db.session.commit()

        assert TASK_REFUSAL in self._edit(admin_authenticated_client, design, campaign)
        assert self._state(design) == ("Design", website.id, [website.id])

    @pytest.mark.parametrize("target", ["shop", "campaign", "website"])
    def test_the_client_of_the_time_decides(
        self, admin_authenticated_client, design, website, campaign, alfa, user, target
    ):
        """The time of the task was corrected to Beta before: the task can follow it or stay, not take it to Alfa."""
        shop = ProjectFactory(name="Shop", client_id=alfa.id)
        _time(campaign, user, task_id=design.id)
        db.session.commit()

        projects = {"shop": shop, "campaign": campaign, "website": website}
        self._edit(admin_authenticated_client, design, projects[target])

        expected = ("Design", website.id) if target == "shop" else ("Renamed", projects[target].id)
        assert self._state(design) == (*expected, [campaign.id])

    def test_bulk_move_leaves_the_tasks_with_time_and_names_them(
        self, admin_authenticated_client, design, website, campaign, user
    ):
        texts = Task(name="Texts", project_id=website.id, created_by=user.id)
        db.session.add(texts)
        _time(website, user, task_id=design.id)
        db.session.commit()

        page = admin_authenticated_client.post(
            "/tasks/bulk-move-project",
            data={"task_ids[]": [design.id, texts.id], "project_id": campaign.id},
            follow_redirects=True,
        ).get_data(as_text=True)

        assert "Successfully moved 1 task to Campaign" in page
        assert "Skipped 1 task(s) with time tracked for another client: Design" in page
        assert "(no permission)" not in page
        assert self._state(design) == ("Design", website.id, [website.id])
        assert self._state(texts) == ("Texts", campaign.id, [])
