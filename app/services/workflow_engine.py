"""
Workflow Engine Service
Handles workflow rule evaluation and execution
"""

import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from marshmallow import Schema, ValidationError

from app import db
from app.constants import ProjectStatus
from app.models import Invoice, KanbanColumn, Project, Task, TimeEntry, User
from app.models.workflow import WorkflowExecution, WorkflowRule
from app.schemas import ProjectRuleUpdateSchema, TaskCreateSchema
from app.utils.db import safe_commit
from app.utils.permissions import user_can_edit_project
from app.utils.scope_filter import user_can_access_project

logger = logging.getLogger(__name__)


class WorkflowActionRefused(ValueError):
    """An action that cannot run for the rule's owner. Its text is shown in the execution history of the rule."""


class WorkflowEngine:
    """Engine for evaluating and executing workflow rules.

    A rule acts for its owner (``rule.user``): an action on a project, a task or time needs the access and the
    permissions that the owner would need to do the same thing by hand.
    """

    @staticmethod
    def evaluate_trigger(rule: WorkflowRule, event: Dict[str, Any]) -> bool:
        """Check if a rule should be triggered by an event"""
        if not rule.enabled:
            return False

        if rule.trigger_type != event.get("type"):
            return False

        # A rule stops together with its owner's access to the application
        owner = rule.user
        if owner is None or not owner.is_active or owner.portal_only:
            return False

        # Before the conditions: they read the data of the event. A check that fails counts as a refusal
        try:
            if not WorkflowEngine._owner_can_open_event(owner, event):
                return False
        except Exception:
            logger.exception("Could not check the event of workflow rule %s", rule.id)
            return False

        # Evaluate additional conditions if present
        if rule.trigger_conditions:
            if not WorkflowEngine._evaluate_conditions(rule.trigger_conditions, event.get("data", {})):
                return False

        return True

    @staticmethod
    def _owner_can_open_event(owner: User, event: Dict[str, Any]) -> bool:
        """Whether the owner of a rule may get the data of an event.

        An event with a user_id is about that user's own task, time or invoice; the project of an assigned task
        may be closed to its assignee. The budget of a project goes to its creator, who may have lost access since.
        An invoice event without a user_id goes to admins and to the user who created the invoice.
        """
        if owner.is_admin:
            return True

        data = event.get("data", {})
        if event.get("type") == "budget_threshold" and "project_id" in data:
            return user_can_access_project(owner, data["project_id"])
        if data.get("user_id") is not None:
            return data["user_id"] == owner.id

        from app.services.invoice_service import InvoiceService

        invoice = WorkflowEngine._find(Invoice, data.get("invoice_id"))
        return invoice is not None and InvoiceService().user_can_access_invoice(invoice, owner.id, False)

    @staticmethod
    def _evaluate_conditions(conditions: List[Dict], event_data: Dict) -> bool:
        """Evaluate trigger conditions against event data"""
        for condition in conditions:
            field = condition.get("field")
            operator = condition.get("operator")
            value = condition.get("value")

            if field not in event_data:
                return False

            event_value = event_data[field]

            if not WorkflowEngine._compare_values(event_value, operator or "", value):
                return False

        return True

    @staticmethod
    def _compare_values(actual: Any, operator: str, expected: Any) -> bool:
        """Compare values based on operator"""
        if operator == "==":
            return actual == expected
        elif operator == "!=":
            return actual != expected
        elif operator == ">":
            return actual > expected
        elif operator == ">=":
            return actual >= expected
        elif operator == "<":
            return actual < expected
        elif operator == "<=":
            return actual <= expected
        elif operator == "in":
            return actual in expected if isinstance(expected, list) else False
        elif operator == "not_in":
            return actual not in expected if isinstance(expected, list) else True
        elif operator == "contains":
            return expected in str(actual) if actual else False
        else:
            logger.warning(f"Unknown operator: {operator}")
            return False

    @staticmethod
    def execute_rule(rule: WorkflowRule, event: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a workflow rule"""
        start_time = time.time()

        try:
            # Evaluate trigger
            if not WorkflowEngine.evaluate_trigger(rule, event):
                return {
                    "success": False,
                    "message": "Trigger conditions not met",
                    "executed": False,
                }

            # Execute actions
            results = []
            refusals: List[str] = []
            context = event.get("data", {})

            for action in rule.actions:
                try:
                    result = WorkflowEngine._perform_action(action, context, rule)
                    results.append({"action": action, "success": True, "result": result})
                except WorkflowActionRefused as refusal:
                    refusals.append(str(refusal))
                    results.append({"action": action, "success": False, "error": str(refusal)})
                except Exception:
                    logger.exception("Error executing action %s", action)
                    results.append({"action": action, "success": False, "error": "Action execution failed"})

            # Log execution
            execution_time_ms = int((time.time() - start_time) * 1000)
            success = all(r.get("success", False) for r in results)

            execution = WorkflowExecution(
                rule_id=rule.id,
                executed_at=datetime.utcnow(),
                success=success,
                error_message=None if success else "; ".join(refusals) or "Some actions failed",
                result=results,
                trigger_event=event,
                execution_time_ms=execution_time_ms,
            )
            db.session.add(execution)

            # Update rule stats
            rule.last_executed_at = datetime.utcnow()
            rule.execution_count += 1

            # Use safe_commit for proper error handling
            if not safe_commit("execute_workflow_rule", {"rule_id": rule.id, "execution_count": rule.execution_count}):
                logger.error(f"Failed to commit workflow execution for rule {rule.id}")
                db.session.rollback()
                return {
                    "success": False,
                    "message": "Database error during workflow execution",
                    "results": results,
                    "execution_time_ms": execution_time_ms,
                }

            return {
                "success": success,
                "message": "Workflow executed successfully" if success else "Some actions failed",
                "results": results,
                "execution_time_ms": execution_time_ms,
            }

        except Exception:
            logger.exception("Error executing workflow rule %s", rule.id)

            execution_time_ms = int((time.time() - start_time) * 1000)
            execution = WorkflowExecution(
                rule_id=rule.id,
                executed_at=datetime.utcnow(),
                success=False,
                error_message="Workflow execution failed",
                result=None,
                trigger_event=event,
                execution_time_ms=execution_time_ms,
            )
            db.session.add(execution)
            # Use safe_commit for proper error handling
            if not safe_commit("execute_workflow_rule_error", {"rule_id": rule.id}):
                logger.error(f"Failed to commit workflow execution error for rule {rule.id}")
                db.session.rollback()

            return {
                "success": False,
                "message": "Workflow execution failed",
                "error": "Workflow execution failed",
            }

    @staticmethod
    def _perform_action(action: Dict[str, Any], context: Dict[str, Any], rule: WorkflowRule) -> Any:
        """Perform a single action"""
        action_type = action.get("type")

        if action_type == "log_time":
            return WorkflowEngine._action_log_time(action, context, rule)
        elif action_type == "send_notification":
            return WorkflowEngine._action_send_notification(action, context)
        elif action_type == "update_status":
            return WorkflowEngine._action_update_status(action, context, rule)
        elif action_type == "assign_task":
            return WorkflowEngine._action_assign_task(action, context, rule)
        elif action_type == "create_task":
            return WorkflowEngine._action_create_task(action, context, rule)
        elif action_type == "update_project":
            return WorkflowEngine._action_update_project(action, context, rule)
        elif action_type == "send_email":
            return WorkflowEngine._action_send_email(action, context)
        elif action_type == "webhook":
            return WorkflowEngine._action_webhook(action, context)
        else:
            raise ValueError(f"Unknown action type: {action_type}")

    @staticmethod
    def _find(model: Any, record_id: Any) -> Any:
        """The record with the id an action or an event names, or None.

        A number above ``2**31 - 1`` does not fit an integer column: PostgreSQL answers it with an error.
        """
        try:
            record_id = int(record_id)
        except (TypeError, ValueError, OverflowError):
            return None
        return db.session.get(model, record_id) if 0 < record_id < 2**31 else None

    @staticmethod
    def _checked(schema: Schema, values: Dict[str, Any]) -> Dict[str, Any]:
        """The values an action sets, as the schema returns them"""
        try:
            return schema.load(values)
        except ValidationError as err:
            details = "; ".join(f"{field}: {' '.join(errors)}" for field, errors in err.messages_dict.items())
            raise WorkflowActionRefused(f"Invalid values. {details}") from err

    @staticmethod
    def _project_for_owner(project_id: Any, rule: WorkflowRule) -> Project:
        """The project of an action, if the rule's owner can open it.

        The answer is the same for a project that does not exist.
        """
        project = WorkflowEngine._find(Project, project_id)
        if project is None or not user_can_access_project(rule.user, project.id):
            raise WorkflowActionRefused("Project not found, or the owner of this rule cannot open it")
        return project

    @staticmethod
    def _task_for_owner(task_id: Any, rule: WorkflowRule, *, assignee_may: bool = False) -> Task:
        """The task of an action, if the rule's owner can change it.

        As on the task pages and in the API: its creator can, and anyone who can edit its project;
        ``assignee_may`` adds the assignees, who can change the status.
        """
        owner = rule.user
        task = WorkflowEngine._find(Task, task_id)
        if task is not None and (
            owner.is_admin
            or task.created_by == owner.id
            or (assignee_may and task.is_assigned_to(owner.id))
            or (user_can_access_project(owner, task.project_id) and user_can_edit_project(owner, task.project))
        ):
            return task
        raise WorkflowActionRefused("Task not found, or the owner of this rule cannot change it")

    @staticmethod
    def _check_task_status(status: Any, project_id: int) -> None:
        """Refuse a status that is not a column of the project's board"""
        if status not in KanbanColumn.get_valid_status_keys(project_id=project_id):
            raise WorkflowActionRefused(f"Invalid task status: {status}")

    @staticmethod
    def _action_log_time(action: Dict, context: Dict, rule: WorkflowRule) -> Dict:
        """Log time for the rule's owner"""
        from app.services.time_tracking_service import TimeTrackingService

        service = TimeTrackingService()

        # Resolve template variables
        project_id = WorkflowEngine._resolve_template(action.get("project_id"), context)
        task_id = WorkflowEngine._resolve_template(action.get("task_id"), context)
        duration = WorkflowEngine._resolve_template(action.get("duration"), context)
        notes = WorkflowEngine._resolve_template(action.get("notes", ""), context)

        if not project_id:
            raise ValueError("project_id is required for log_time action")
        project = WorkflowEngine._project_for_owner(project_id, rule)

        # Calculate start/end time from duration
        from datetime import timedelta

        end_time = datetime.utcnow()
        start_time = end_time - timedelta(hours=float(duration) if duration else 0)

        result = service.create_manual_entry(
            user_id=rule.user_id,
            project_id=project.id,
            start_time=start_time,
            end_time=end_time,
            task_id=int(task_id) if task_id else None,
            notes=notes,
            billable=action.get("billable", True),
        )
        if not result["success"]:
            raise WorkflowActionRefused(result["message"])

        return {"logged": True, "time_entry_id": result["entry"].id}

    @staticmethod
    def _action_send_notification(action: Dict, context: Dict) -> Dict:
        """Send notification"""
        from app.utils.notification_service import NotificationService

        service = NotificationService()

        title = WorkflowEngine._resolve_template(action.get("title", ""), context)
        message = WorkflowEngine._resolve_template(action.get("message", ""), context)
        user_id = WorkflowEngine._resolve_template(action.get("user_id"), context) or context.get("user_id")

        if not user_id:
            raise ValueError("user_id is required for send_notification action")

        service.send_notification(
            user_id=int(user_id),
            title=title,
            message=message,
            type=action.get("notification_type", "info"),
            priority=action.get("priority", "normal"),
        )

        return {"sent": True, "user_id": user_id}

    @staticmethod
    def _action_update_status(action: Dict, context: Dict, rule: WorkflowRule) -> Dict:
        """Update task/project status"""
        entity_type = action.get("entity_type")  # 'task' or 'project'
        entity_id = WorkflowEngine._resolve_template(action.get("entity_id"), context)
        status = action.get("status")

        if entity_type == "task":
            task = WorkflowEngine._task_for_owner(entity_id, rule, assignee_may=True)
            WorkflowEngine._check_task_status(status, task.project_id)
            task.status = status
            if not safe_commit("workflow_update_task_status", {"task_id": entity_id, "status": status}):
                db.session.rollback()
                raise ValueError(f"Failed to update task {entity_id} status")
            return {"updated": True, "entity": "task", "id": entity_id}
        elif entity_type == "project":
            project = WorkflowEngine._project_for_owner(entity_id, rule)
            if status not in {s.value for s in ProjectStatus}:
                raise WorkflowActionRefused(f"Invalid project status: {status}")
            # Archiving and unarchiving have a permission of their own
            archiving = status == "archived" or (project.status == "archived" and status == "active")
            if not user_can_edit_project(rule.user, project) and not (
                archiving and rule.user.has_permission("archive_projects")
            ):
                raise WorkflowActionRefused("The owner of this rule cannot change the status of the project")
            project.status = status
            if not safe_commit("workflow_update_project_status", {"project_id": entity_id, "status": status}):
                db.session.rollback()
                raise ValueError(f"Failed to update project {entity_id} status")
            return {"updated": True, "entity": "project", "id": entity_id}

        raise ValueError(f"Entity not found: {entity_type} {entity_id}")

    @staticmethod
    def _action_assign_task(action: Dict, context: Dict, rule: WorkflowRule) -> Dict:
        """Assign task to user"""
        task_id = WorkflowEngine._resolve_template(action.get("task_id"), context)
        user_id = WorkflowEngine._resolve_template(action.get("user_id"), context)

        task = WorkflowEngine._task_for_owner(task_id, rule)
        assignee = WorkflowEngine._find(User, user_id)
        if assignee is None:
            raise WorkflowActionRefused("Selected user does not exist")
        task.set_assignees([assignee.id])
        if not safe_commit("workflow_assign_task", {"task_id": task_id, "user_id": user_id}):
            db.session.rollback()
            raise ValueError(f"Failed to assign task {task_id} to user {user_id}")

        return {"assigned": True, "task_id": task_id, "user_id": user_id}

    @staticmethod
    def _action_create_task(action: Dict, context: Dict, rule: WorkflowRule) -> Dict:
        """Create a new task"""
        project_id = WorkflowEngine._resolve_template(action.get("project_id"), context)
        name = WorkflowEngine._resolve_template(action.get("name"), context)
        description = WorkflowEngine._resolve_template(action.get("description", ""), context)

        if not project_id or not name:
            raise ValueError("project_id and name are required for create_task action")

        project = WorkflowEngine._project_for_owner(project_id, rule)
        status = action.get("status", "todo")
        WorkflowEngine._check_task_status(status, project.id)
        values = {"name": str(name).strip(), "priority": action.get("priority", "medium")}
        values = WorkflowEngine._checked(TaskCreateSchema(only=("name", "priority")), values)

        task = Task(
            project_id=project.id,
            description=description,
            status=status,
            created_by=rule.user_id,
            **values,
        )
        db.session.add(task)
        if not safe_commit("workflow_create_task", {"project_id": project_id, "name": name}):
            db.session.rollback()
            raise ValueError(f"Failed to create task in project {project_id}")

        return {"created": True, "task_id": task.id}

    @staticmethod
    def _action_update_project(action: Dict, context: Dict, rule: WorkflowRule) -> Dict:
        """Update the fields of a project that ``ProjectRuleUpdateSchema`` lists"""
        from app.services.project_service import ProjectService

        project_id = WorkflowEngine._resolve_template(action.get("project_id"), context)

        project = WorkflowEngine._project_for_owner(project_id, rule)
        if not user_can_edit_project(rule.user, project):
            raise WorkflowActionRefused("The owner of this rule cannot edit the project")

        updates = {
            key: WorkflowEngine._resolve_template(value, context) for key, value in action.get("updates", {}).items()
        }
        updates = WorkflowEngine._checked(ProjectRuleUpdateSchema(), updates)

        result = ProjectService().update_project(project.id, rule.user_id, **updates)
        if not result["success"]:
            raise WorkflowActionRefused(result["message"])

        return {"updated": True, "project_id": project_id}

    @staticmethod
    def _action_send_email(action: Dict, context: Dict) -> Dict:
        """Send email"""
        from app.utils.email import send_template_email

        to = WorkflowEngine._resolve_template(action.get("to"), context)
        subject = WorkflowEngine._resolve_template(action.get("subject"), context)
        template = str(action.get("template"))
        data = action.get("data", {})

        if not template.startswith("email/") or ".." in template:
            raise WorkflowActionRefused(
                "An email needs a template from the email folder, such as email/client_notification.html"
            )

        # Resolve template variables in data
        resolved_data = {k: WorkflowEngine._resolve_template(v, context) for k, v in data.items()}

        send_template_email(to=to, subject=subject, template=template, **resolved_data)

        return {"sent": True, "to": to}

    @staticmethod
    def _action_webhook(action: Dict, context: Dict) -> Dict:
        """Trigger webhook"""
        import requests

        from app.utils.outbound_url import UnsafeOutboundURL, validate_outbound_url

        url = action.get("url")
        method = action.get("method", "POST")
        payload = action.get("payload", {})

        if not url:
            return {"sent": False, "error": "missing url"}

        # Resolve template variables in URL and payload, then block SSRF targets
        url = WorkflowEngine._resolve_template(url, context)
        try:
            url = validate_outbound_url(url)
        except UnsafeOutboundURL:
            logger.warning("Blocked unsafe outbound webhook URL for workflow action")
            return {"sent": False, "error": "unsafe url"}

        resolved_payload = {k: WorkflowEngine._resolve_template(v, context) for k, v in payload.items()}

        response = requests.request(method=method, url=url, json=resolved_payload, timeout=10, allow_redirects=False)

        return {"sent": True, "status_code": response.status_code}

    @staticmethod
    def _resolve_template(value: Any, context: Dict) -> Any:
        """Resolve template variables like {{task.name}}"""
        if isinstance(value, str):
            import re

            def replace_var(match):
                var_path = match.group(1).strip()
                parts = var_path.split(".")
                result = context
                for part in parts:
                    if isinstance(result, dict):
                        result = result.get(part)
                    elif hasattr(result, part):
                        result = getattr(result, part)
                    else:
                        return match.group(0)  # Return original if not found
                return str(result) if result is not None else ""

            return re.sub(r"\{\{([^}]+)\}\}", replace_var, value)
        return value

    @staticmethod
    def trigger_event(event_type: str, event_data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Trigger workflow evaluation for an event.

        event_data should include user_id for rule scoping. Optional keys vary by trigger
        (task_id, invoice_id, entry_id, task, invoice, etc.) for template variables.
        """
        query = WorkflowRule.query.filter(
            WorkflowRule.trigger_type == event_type,
            WorkflowRule.enabled == True,  # noqa: E712
        )
        user_id = event_data.get("user_id")
        if user_id is not None:
            query = query.filter(WorkflowRule.user_id == user_id)

        rules = query.order_by(WorkflowRule.priority.desc()).all()

        event = {"type": event_type, "data": event_data}
        results = []

        for rule in rules:
            try:
                result = WorkflowEngine.execute_rule(rule, event)
                results.append({"rule_id": rule.id, "rule_name": rule.name, **result})
            except Exception:
                logger.exception("Error executing rule %s", rule.id)
                results.append(
                    {"rule_id": rule.id, "rule_name": rule.name, "success": False, "error": "Workflow execution failed"}
                )

        return results
