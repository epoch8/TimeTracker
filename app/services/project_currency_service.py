"""
Service for the currency of clients and projects.

A project uses its own currency, else its client's. Amounts already entered are in that currency and are
never converted, so it can be filled in once and is no longer changed when there are hours, documents or a prepayment.
"""

from collections import Counter
from typing import Any, Dict, List, Optional

from flask_babel import gettext as _
from flask_babel import ngettext
from sqlalchemy.orm import Query

from app import db
from app.models import Client, Expense, Invoice, Prepayment, Project, ProjectCost, RecurringInvoice, TimeEntry
from app.repositories import ProjectRepository
from app.utils.hour_rates import hours_in_other_currency
from app.utils.invoice_currency import clean_currency_code


class ProjectCurrencyService:
    """Rules for filling in and changing the currency of a client or a project"""

    def code_error(self, currency_code: Any) -> Optional[Dict[str, Any]]:
        """
        Why the code cannot be saved on a new client or project.

        Returns:
            dict with 'success', 'message' and 'error' keys, or None for an empty or correct code
        """
        try:
            clean_currency_code(currency_code)
        except ValueError:
            message = _("Currency must be a known code of three letters, for example USD.")
            return {"success": False, "message": message, "error": "invalid_currency"}
        return None

    def project_change_error(self, project: Project, changes: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Why the project cannot get these values: ``currency_code``, ``client_id`` or both.

        Another client matters too: a project without a currency of its own uses the client's.

        Args:
            project: The project to change
            changes: The new values

        Returns:
            dict with 'success', 'message' and 'error' keys, or None when the values can be saved
        """
        error = self.code_error(changes.get("currency_code"))
        if error:
            return error
        currency = project.currency_code
        if "currency_code" in changes:
            currency = clean_currency_code(changes["currency_code"])
        before = project.effective_currency
        after = currency or self._client_currency(project, changes)
        if before == after or before is None:
            return None

        # With the row locked, a time entry or document that is saved first is counted by the check
        ProjectRepository().lock(project)
        documents = (TimeEntry, Invoice, Expense, ProjectCost, Prepayment)
        used = [model.query.filter_by(project_id=project.id) for model in documents]
        if not self._any(used):
            return None
        return self._blocked(
            _(
                "This project already has hours, documents or a prepayment, so its currency (%(currency)s) "
                "cannot be changed. Create a new project for work in another currency.",
                currency=project.budget_currency(),
            )
        )

    def client_change_error(self, client: Client, currency_code: Any) -> Optional[Dict[str, Any]]:
        """
        Why the client cannot get this currency. Its hours, documents and prepayments keep the present one.

        Returns:
            dict with 'success', 'message' and 'error' keys, or None when the currency can be saved
        """
        error = self.code_error(currency_code)
        if error or client.currency_code in (None, clean_currency_code(currency_code)):
            return error
        projects = db.session.query(Project.id).filter_by(client_id=client.id)
        used = [
            TimeEntry.query.filter(TimeEntry.for_client(client.id)),
            Invoice.query.filter_by(client_id=client.id),
            Expense.query.filter(db.or_(Expense.client_id == client.id, Expense.project_id.in_(projects))),
            ProjectCost.query.filter(ProjectCost.project_id.in_(projects)),
            Prepayment.query.filter_by(client_id=client.id),
        ]
        if not self._any(used):
            return None
        return self._blocked(
            _(
                "This client already has hours, documents or a prepayment, so its currency cannot be changed. "
                "Set the currency on the project instead."
            )
        )

    def first_fill_warnings(self, currency: str, client: Client, project: Optional[Project] = None) -> List[str]:
        """
        What to look at when the currency is filled in for the first time: records in other currencies, and
        hours at the client's rate that no longer count in the budget of a project in another currency.

        Args:
            currency: The currency filled in
            client: The client, or the client of the project
            project: The project, when the currency is filled in on a project

        Returns:
            One sentence per kind of record and currency, without amounts
        """
        own_currency = [project] if project is not None else client.projects.all()
        hours = Counter(code for amounts in hours_in_other_currency(own_currency).values() for code in amounts)
        if project is not None:
            projects = db.session.query(Project.id).filter_by(id=project.id)
        else:
            projects = db.session.query(Project.id).filter_by(client_id=client.id, currency_code=None)
        expense_of_client = Expense.project_id.in_(projects)
        if project is None:
            without_project = db.and_(Expense.client_id == client.id, Expense.project_id.is_(None))
            expense_of_client = db.or_(expense_of_client, without_project)

        unbilled: Dict[str, int] = {}
        for query in (
            self._in_other_currencies(Expense, currency).filter(expense_of_client, Expense.status != "rejected"),
            self._in_other_currencies(ProjectCost, currency).filter(ProjectCost.project_id.in_(projects)),
        ):
            for code, count in query.filter_by(billable=True, invoiced=False):
                unbilled[code] = unbilled.get(code, 0) + count
        recurring = self._in_other_currencies(RecurringInvoice, currency).filter(
            RecurringInvoice.project_id.in_(projects), RecurringInvoice.is_active.is_(True)
        )
        return (
            [
                ngettext(
                    "%(num)d unbilled expense or cost is in %(currency)s. Check its currency.",
                    "%(num)d unbilled expenses or costs are in %(currency)s. Check their currency.",
                    count,
                    currency=code,
                )
                for code, count in sorted(unbilled.items())
            ]
            + [
                ngettext(
                    "%(num)d active recurring invoice is in %(currency)s. Check its currency.",
                    "%(num)d active recurring invoices are in %(currency)s. Check their currency.",
                    count,
                    currency=code,
                )
                for code, count in sorted(recurring)
            ]
            + [
                ngettext(
                    "The hours of %(num)d project are at the client's rate in %(currency)s: they no longer count in its "
                    "budget. Set a rate on the project.",
                    "The hours of %(num)d projects are at the client's rate in %(currency)s: they no longer count in their "
                    "budgets. Set a rate on the projects.",
                    count,
                    currency=code,
                )
                for code, count in sorted(hours.items())
            ]
        )

    @staticmethod
    def _client_currency(project: Project, changes: Dict[str, Any]) -> Optional[str]:
        if "client_id" not in changes:
            return project.client_obj.currency_code if project.client_obj else None
        client = db.session.get(Client, changes["client_id"]) if changes["client_id"] else None
        return client.currency_code if client else None

    @staticmethod
    def _in_other_currencies(model: Any, currency: str) -> Query:
        """Number of the model's rows per currency other than this one"""
        code = db.func.upper(model.currency_code)
        return db.session.query(code, db.func.count(model.id)).filter(code != currency).group_by(code)

    @staticmethod
    def _any(queries: List[Query]) -> bool:
        return bool(db.session.query(db.or_(*(query.exists() for query in queries))).scalar())

    @staticmethod
    def _blocked(message: str) -> Dict[str, Any]:
        return {"success": False, "message": message, "error": "currency_change_blocked"}
