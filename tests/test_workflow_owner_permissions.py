"""Workflow actions run with the permissions of the rule's owner: a rule does what its owner can do by hand."""

from decimal import Decimal

import pytest
from factories import InvoiceFactory, ProjectFactory, TimeEntryFactory, UserFactory

from app import db
from app.models import Permission, Project, Role, Task, TimeEntry
from app.models.workflow import WorkflowExecution, WorkflowRule
from app.services.workflow_engine import WorkflowEngine
from app.utils.workflow_bridge import fire_budget_threshold_workflow, trigger_workflow_event

pytestmark = [pytest.mark.integration]


@pytest.fixture
def colleague(app):
    """Another employee, whose projects ``user`` cannot open."""
    person = UserFactory()
    db.session.commit()
    return person


@pytest.fixture
def closed_project(colleague):
    """A project of the colleague with one task and one time entry."""
    project = ProjectFactory(created_by=colleague.id)
    db.session.add(Task(project_id=project.id, name="Design", created_by=colleague.id))
    TimeEntryFactory(user_fk=colleague, project_fk=project)
    db.session.commit()
    return project


def _allow(user, *permissions):
    """Give ``user`` one more role with these permissions."""
    role = Role(name="extra")
    db.session.add(role)
    for name in permissions:
        role.add_permission(Permission.query.filter_by(name=name).one())
    user.roles.append(role)
    db.session.commit()


def _rule(owner, *actions, trigger="task_completed", conditions=None):
    rule = WorkflowRule(name="Rule", trigger_type=trigger, actions=list(actions), user_id=owner.id, created_by=owner.id)
    rule.trigger_conditions = conditions
    db.session.add(rule)
    db.session.commit()
    return rule


def _run(owner, *actions, **data):
    """Run a new rule of ``owner`` for an event with this data."""
    event = {"type": "task_completed", "data": {"user_id": owner.id, **data}}
    return WorkflowEngine.execute_rule(_rule(owner, *actions), event)


def _state(project):
    """What the database holds of the project, its tasks and its time."""
    db.session.expire_all()
    saved = db.session.get(Project, project.id)
    tasks = [(task.name, task.status, task.assignee_ids) for task in saved.tasks]
    return saved.name, saved.status, saved.client_id, saved.created_by, tasks, saved.time_entries.count()


@pytest.mark.security
@pytest.mark.parametrize(
    "action",
    [
        {"type": "log_time", "project_id": "{{project_id}}", "duration": 1},
        {"type": "create_task", "project_id": "{{project_id}}", "name": "New"},
        {"type": "update_project", "project_id": "{{project_id}}", "updates": {"name": "Renamed"}},
        {"type": "update_status", "entity_type": "project", "entity_id": "{{project_id}}", "status": "archived"},
        {"type": "update_status", "entity_type": "task", "entity_id": "{{task_id}}", "status": "done"},
        {"type": "assign_task", "task_id": "{{task_id}}", "user_id": "{{user_id}}"},
    ],
    ids=["log_time", "create_task", "update_project", "project_status", "task_status", "assign_task"],
)
def test_project_the_owner_cannot_open_stays_as_it_is(user, closed_project, action):
    before = _state(closed_project)

    result = _run(user, action, project_id=closed_project.id, task_id=closed_project.tasks.one().id)

    assert result["success"] is False
    assert _state(closed_project) == before


@pytest.mark.security
@pytest.mark.parametrize(
    "updates",
    [
        {"client_id": "{{client_id}}"},
        {"currency_code": "USD"},
        {"created_by": "{{user_id}}"},
        {"name": " "},
        {"budget_amount": -1},
        {"hourly_rate": "NaN"},
        {"color": "red"},
        {"status": "finished"},
    ],
    ids=lambda updates: next(iter(updates)),
)
def test_update_project_refuses_other_fields_and_invalid_values(user, project, closed_project, updates):
    _allow(user, "edit_own_projects")
    before = _state(project)

    action = {"type": "update_project", "project_id": project.id, "updates": {"name": "Renamed", **updates}}
    result = _run(user, action, client_id=closed_project.client_id)

    assert result["success"] is False
    assert next(iter(updates)) in WorkflowExecution.query.one().error_message
    assert _state(project) == before


def test_owner_edits_a_project_through_a_rule(user, project):
    _allow(user, "edit_own_projects")
    updates = {
        "name": "{{title}}",
        "description": "",
        "code": " web ",
        "billable": "false",
        "hourly_rate": "90.5",
        "budget_amount": 1000,
        "budget_threshold_percent": "70",
        "color": "#3b82f6",
    }

    result = _run(user, {"type": "update_project", "project_id": str(project.id), "updates": updates}, title="Shop")

    assert result["success"] is True
    db.session.refresh(project)
    assert (project.name, project.description, project.code, project.billable) == ("Shop", None, "WEB", False)
    assert (project.hourly_rate, project.budget_amount) == (Decimal("90.50"), Decimal("1000.00"))
    assert (project.budget_threshold_percent, project.color) == (70, "#3b82f6")


@pytest.mark.parametrize(
    "permission, status, allowed",
    [
        ("edit_own_projects", "inactive", True),
        ("edit_own_projects", "archived", True),
        ("archive_projects", "archived", True),
        ("archive_projects", "inactive", False),
        ("view_own_projects", "archived", False),
    ],
)
def test_project_status_needs_the_same_permission_as_the_project_page(user, project, permission, status, allowed):
    _allow(user, permission)

    action = {"type": "update_status", "entity_type": "project", "entity_id": project.id, "status": status}

    assert _run(user, action)["success"] is allowed
    assert _state(project)[1] == (status if allowed else "active")


@pytest.mark.parametrize("creator", [True, False], ids=["creator", "assignee"])
def test_assignee_moves_a_task_and_only_its_creator_assigns_it(user, colleague, closed_project, creator):
    task = Task(project_id=closed_project.id, name="Texts", created_by=(user if creator else colleague).id)
    db.session.add(task)
    task.set_assignees([] if creator else [user.id])
    db.session.commit()

    status = {"type": "update_status", "entity_type": "task", "entity_id": task.id, "status": "review"}
    assign = {"type": "assign_task", "task_id": task.id, "user_id": colleague.id}
    no_such_column = {**status, "status": "shipped"}
    result = _run(user, status, assign, no_such_column, task_id=task.id, project_id=closed_project.id)

    assert [entry["success"] for entry in result["results"]] == [True, creator, False]
    db.session.refresh(task)
    assert (task.status, task.assignee_ids) == ("review", [colleague.id if creator else user.id])


def test_created_task_belongs_to_the_owner_and_is_checked_as_in_the_form(user, project):
    task = {"type": "create_task", "project_id": project.id, "name": " Follow up "}
    result = _run(user, task, {**task, "name": " "}, {**task, "name": "x" * 201}, {**task, "priority": "asap"})

    assert [entry["success"] for entry in result["results"]] == [True, False, False, False]
    assert [(task.name, task.created_by) for task in project.tasks] == [("Follow up", user.id)]


@pytest.mark.parametrize("template", ["base.html", None])
def test_email_of_a_rule_uses_only_email_templates(user, monkeypatch, template):
    sent = []
    monkeypatch.setattr("app.utils.email.send_template_email", lambda **email: sent.append(email["template"]))
    email = {"type": "send_email", "to": "someone@example.com", "subject": "Hello", "template": template}

    result = _run(user, email, {**email, "template": "email/test_email.html"})

    assert [entry["success"] for entry in result["results"]] == [False, True]
    assert sent == ["email/test_email.html"]


@pytest.mark.parametrize("change", [{"is_active": False}, {"portal_only": True}], ids=["deactivated", "portal_only"])
def test_rule_stops_when_its_owner_cannot_use_the_application(user, project, change):
    for name, value in change.items():
        setattr(user, name, value)
    db.session.commit()

    result = _run(user, {"type": "create_task", "project_id": project.id, "name": "Follow up"})

    assert (result["success"], result.get("executed")) == (False, False)
    assert project.tasks.count() == 0


def test_event_runs_only_the_rules_of_those_who_can_open_its_invoice_or_project(
    user, colleague, admin_user, closed_project
):
    invoice = InvoiceFactory(project_fk=closed_project, created_by=colleague.id)
    # A rule that does not run leaves no row in the history, even when its condition is not valid
    _rule(user, trigger="invoice_created", conditions=["not a condition"])
    invoices = [_rule(owner, trigger="invoice_created") for owner in (user, colleague, admin_user)]
    budgets = [_rule(owner, trigger="budget_threshold") for owner in (user, colleague)]

    trigger_workflow_event("invoice.created", {"invoice_id": invoice.id, "project_id": closed_project.id})
    for owner in (user, colleague):
        fire_budget_threshold_workflow(closed_project, {}, user_id=owner.id)

    ran = {execution.rule_id for execution in WorkflowExecution.query.all()}
    assert ran == {invoices[1].id, invoices[2].id, budgets[1].id}


def test_history_keeps_the_time_a_rule_logged_and_the_reasons_of_refusals(admin_authenticated_client, user, project):
    """Also when an admin tests the rule: it acts for its owner."""
    archived = ProjectFactory(created_by=user.id, status="archived")
    db.session.commit()
    rename = {"type": "update_project", "project_id": project.id, "updates": {"name": "Renamed"}}
    log_time = {"type": "log_time", "project_id": project.id, "duration": 1}
    rule = _rule(user, rename, log_time, {**log_time, "project_id": archived.id})

    answer = admin_authenticated_client.post(f"/api/workflows/{rule.id}/test", json={}).get_json()

    assert [entry["success"] for entry in answer["results"]] == [False, True, False]
    assert _state(project)[0] == "Test Project"
    entry = TimeEntry.query.one()
    assert (entry.user_id, entry.project_id) == (user.id, project.id)
    execution = WorkflowExecution.query.one()
    assert execution.result[1]["result"]["time_entry_id"] == entry.id
    assert "cannot edit the project" in execution.error_message and "archived project" in execution.error_message
