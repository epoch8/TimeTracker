from datetime import datetime
from decimal import Decimal
from typing import Dict, Iterable, Optional, Set

from sqlalchemy.orm import validates

from app import db


class Project(db.Model):
    """Project model for client projects with billing information"""

    __tablename__ = "projects"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False, index=True)
    client_id = db.Column(db.Integer, db.ForeignKey("clients.id"), nullable=False, index=True)
    quote_id = db.Column(db.Integer, db.ForeignKey("quotes.id"), nullable=True, index=True)
    description = db.Column(db.Text, nullable=True)
    billable = db.Column(db.Boolean, default=True, nullable=False)
    hourly_rate = db.Column(db.Numeric(9, 2), nullable=True)
    # Currency of the project's rates and budget; empty: the client's (see effective_currency)
    currency_code = db.Column(db.String(3), nullable=True)
    billing_ref = db.Column(db.String(100), nullable=True)
    # How hours became lines on the project's last invoice: the default for the next one
    last_hours_layout = db.Column(db.String(20), nullable=True)
    last_line_template = db.Column(db.String(255), nullable=True)
    # Short project code for compact display (e.g., on Kanban cards)
    code = db.Column(db.String(20), nullable=True, unique=True, index=True)
    status = db.Column(db.String(20), default="active", nullable=False)  # 'active', 'inactive', or 'archived'
    # Estimates & budgets
    estimated_hours = db.Column(db.Float, nullable=True)
    budget_amount = db.Column(db.Numeric(10, 2), nullable=True)
    budget_threshold_percent = db.Column(db.Integer, nullable=False, default=80)  # alert when exceeded
    custom_fields = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
    last_used_at = db.Column(db.DateTime, nullable=True, index=True)
    # Archiving metadata
    archived_at = db.Column(db.DateTime, nullable=True, index=True)
    archived_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    archived_reason = db.Column(db.Text, nullable=True)
    # Gantt chart bar color (hex e.g. #3b82f6)
    color = db.Column(db.String(7), nullable=True)

    # Relationships
    time_entries = db.relationship("TimeEntry", backref="project", lazy="dynamic", cascade="all, delete-orphan")
    tasks = db.relationship("Task", backref="project", lazy="dynamic", cascade="all, delete-orphan")
    costs = db.relationship("ProjectCost", backref="project", lazy="dynamic", cascade="all, delete-orphan")
    extra_goods = db.relationship("ExtraGood", backref="project", lazy="dynamic", cascade="all, delete-orphan")
    # comments relationship is defined via backref in Comment model

    def __init__(
        self,
        name,
        client_id=None,
        description=None,
        billable=True,
        hourly_rate=None,
        billing_ref=None,
        client=None,
        budget_amount=None,
        budget_threshold_percent=80,
        code=None,
        created_by=None,
        status="active",
        currency_code=None,
    ):
        """Create a Project.

        Backward-compatible initializer that accepts either client_id or client name.
        If client name is provided and client_id is not, the corresponding Client
        record will be found or created on the fly and client_id will be set.

        created_by sets the project owner for per-user workspace scope (nullable for legacy rows).
        """
        from .client import Client  # local import to avoid circular dependencies

        self.name = name.strip()
        self.description = description.strip() if description else None
        self.billable = billable
        self.hourly_rate = Decimal(str(hourly_rate)) if hourly_rate else None
        self.billing_ref = billing_ref.strip() if billing_ref else None
        self.code = code.strip().upper() if code and code.strip() else None
        self.budget_amount = Decimal(str(budget_amount)) if budget_amount else None
        self.budget_threshold_percent = budget_threshold_percent if budget_threshold_percent else 80
        self.status = status
        self.currency_code = currency_code

        resolved_client_id = client_id
        if resolved_client_id is None and client:
            # Find or create client by name
            client_name = client.strip()
            existing = Client.query.filter_by(name=client_name).first()
            if existing:
                resolved_client_id = existing.id
            else:
                new_client = Client(name=client_name)
                db.session.add(new_client)
                # Flush to obtain id without committing the whole transaction
                try:
                    db.session.flush()
                    resolved_client_id = new_client.id
                except Exception:
                    # If flush fails, fallback to committing
                    db.session.commit()
                    resolved_client_id = new_client.id

        self.client_id = resolved_client_id
        self.created_by = created_by

    @validates("currency_code")
    def _clean_currency_code(self, _key: str, value: Optional[str]) -> Optional[str]:
        from app.utils.invoice_currency import clean_currency_code

        return clean_currency_code(value)

    def __repr__(self):
        return f'<Project {self.name} ({self.client_obj.name if self.client_obj else "Unknown Client"})>'

    @property
    def client(self):
        """Get client name for backward compatibility"""
        return self.client_obj.name if self.client_obj else "Unknown Client"

    @property
    def is_active(self):
        """Check if project is active"""
        return self.status == "active"

    @property
    def is_archived(self):
        """Check if project is archived"""
        return self.status == "archived"

    @property
    def has_client_work(self) -> bool:
        """Whether the project holds time, costs, invoices, or comments or files shared with its client.

        Any such row counts, whatever its status: a paused recurring invoice still bills its own client, and a
        purchase order becomes a billable cost when it is received.
        """
        from .comment import Comment
        from .expense import Expense
        from .extra_good import ExtraGood
        from .invoice import Invoice
        from .mileage import Mileage
        from .per_diem import PerDiem
        from .project_attachment import ProjectAttachment
        from .project_cost import ProjectCost
        from .purchase_order import PurchaseOrder
        from .recurring_invoice import RecurringInvoice
        from .recurring_project_cost import RecurringProjectCost
        from .time_entry import TimeEntry

        costs = (Expense, Mileage, PerDiem, ProjectCost, RecurringProjectCost, ExtraGood, PurchaseOrder)
        used = [db.exists().where(m.project_id == self.id) for m in (TimeEntry, Invoice, RecurringInvoice, *costs)]
        shared_comment = db.or_(Comment.is_internal.is_(False), Comment.is_client_comment.is_(True))
        used.append(db.exists().where(Comment.project_id == self.id, shared_comment))
        shared_file = ProjectAttachment.is_visible_to_client.is_(True)
        used.append(db.exists().where(ProjectAttachment.project_id == self.id, shared_file))
        return bool(db.session.query(db.or_(*used)).scalar())

    @property
    def archived_by_user(self):
        """Get the user who archived this project"""
        if self.archived_by:
            from .user import User

            return User.query.get(self.archived_by)
        return None

    @property
    def code_display(self):
        """Return configured short code or a fallback derived from project name.

        Fallback: first 4 non-space characters of the project name, uppercased.
        """
        if self.code:
            return self.code
        try:
            base = (self.name or "").replace(" ", "")
            return (base.upper()[:4]) if base else ""
        except Exception:
            return ""

    @property
    def total_hours(self):
        """Calculate total hours spent on this project"""
        from .time_entry import TimeEntry

        total_seconds = (
            db.session.query(db.func.sum(TimeEntry.duration_seconds))
            .filter(TimeEntry.project_id == self.id, TimeEntry.end_time.isnot(None))
            .scalar()
            or 0
        )
        return round(total_seconds / 3600, 2)

    @property
    def total_billable_hours(self):
        """Calculate total billable hours spent on this project"""
        from .time_entry import TimeEntry

        total_seconds = (
            db.session.query(db.func.sum(TimeEntry.duration_seconds))
            .filter(TimeEntry.project_id == self.id, TimeEntry.end_time.isnot(None), TimeEntry.billable == True)
            .scalar()
            or 0
        )
        return round(total_seconds / 3600, 2)

    @property
    def estimated_cost(self):
        """Value of the billable hours; 0 when the project itself is not billable"""
        return self.billable_time_amount if self.billable else 0.0

    @property
    def total_costs(self):
        """Calculate total project costs (expenses), in the project's currency when it has one"""
        from .project_cost import ProjectCost

        if self.effective_currency:
            return float(ProjectCost.get_totals_by_currency(self.id).get(self.effective_currency, 0))
        total = (
            db.session.query(db.func.sum(ProjectCost.amount)).filter(ProjectCost.project_id == self.id).scalar() or 0
        )
        return float(total)

    @property
    def total_billable_costs(self):
        """Calculate total billable project costs, in the project's currency when it has one"""
        from .project_cost import ProjectCost

        if self.effective_currency:
            return float(ProjectCost.get_billable_totals_by_currency(self.id).get(self.effective_currency, 0))
        total = (
            db.session.query(db.func.sum(ProjectCost.amount))
            .filter(ProjectCost.project_id == self.id, ProjectCost.billable == True)
            .scalar()
            or 0
        )
        return float(total)

    @property
    def total_project_value(self):
        """Calculate total project value (billable hours + billable costs)"""
        return self.estimated_cost + self.total_billable_costs

    @property
    def amounts_not_counted(self) -> Dict[str, float]:
        """Costs and hours in other currencies, left out of the totals above: ``{currency code: amount}``.

        Empty when the project has no currency: then the totals add up everything.
        """
        from .project_cost import ProjectCost

        if not self.effective_currency:
            return {}
        return self._in_other_currencies(ProjectCost.get_totals_by_currency(self.id), self.effective_currency)

    def _in_other_currencies(self, costs: Dict[str, Decimal], currency: str) -> Dict[str, float]:
        """The costs that are not in the currency, together with the hours at a client's rate in another one."""
        from app.utils.hour_rates import hours_in_other_currency, round_money

        amounts = {code: amount for code, amount in costs.items() if code != currency}
        for code, amount in hours_in_other_currency([self]).get(self.id, {}).items():
            amounts[code] = amounts.get(code, Decimal("0")) + round_money(amount)
        return {code: float(amount) for code, amount in sorted(amounts.items())}

    @property
    def actual_hours(self):
        """Alias for total hours for clarity in estimates vs actuals."""
        return self.total_hours

    @property
    def effective_currency(self) -> Optional[str]:
        """The project's currency, else its client's; None when neither is filled in."""
        return self.currency_code or (self.client_obj.currency_code if self.client_obj else None)

    def budget_currency(self) -> str:
        """Currency of the budget: the project's or its client's, else the default one from the settings."""
        from .settings import Settings

        return self.effective_currency or (Settings.get_settings().currency or "EUR").strip().upper()

    @property
    def budget_consumed_amount(self):
        """Budget used so far: billable time plus billable project costs in the budget's currency."""
        return self.billable_time_amount + float(self._budget_costs())

    def _budget_costs(self) -> Decimal:
        """Billable project costs in the budget's currency"""
        from .project_cost import ProjectCost

        return ProjectCost.get_billable_totals_by_currency(self.id).get(self.budget_currency(), Decimal("0"))

    @classmethod
    def budget_consumed_amounts(cls, projects: Iterable["Project"]) -> Dict[int, Decimal]:
        """Budget used by each of the projects as ``{project id: Decimal}``, not rounded, to be added up or shown."""
        from app.utils.hour_rates import billable_hours_amount

        projects = list(projects)
        hours = billable_hours_amount([project.id for project in projects])
        return {project.id: hours.get(project.id, Decimal("0")) + project._budget_costs() for project in projects}

    @property
    def budget_costs_not_counted(self) -> Dict[str, float]:
        """Billable costs and hours in other currencies, left out of the budget used: ``{currency code: amount}``."""
        from .project_cost import ProjectCost

        return self._in_other_currencies(ProjectCost.get_billable_totals_by_currency(self.id), self.budget_currency())

    @classmethod
    def ids_with_budget_costs_not_counted(cls, projects: Iterable["Project"]) -> Set[int]:
        """Those of the projects with a currency whose ``budget_costs_not_counted`` is not empty.

        Nothing is read for projects without a currency.
        """
        from app.utils.hour_rates import hours_in_other_currency

        from .project_cost import ProjectCost

        currencies = {project.id: project.effective_currency for project in projects if project.effective_currency}
        if not currencies:
            return set()
        costs = (
            db.session.query(ProjectCost.project_id, ProjectCost.currency_code)
            .filter(ProjectCost.project_id.in_(currencies), ProjectCost.billable.is_(True))
            .distinct()
        )
        ids = {project_id for project_id, code in costs if code.strip().upper() != currencies[project_id]}
        return ids | set(hours_in_other_currency(projects))

    @property
    def billable_time_amount(self):
        """Value of the billable hours at the rates an invoice uses (person and date, project, client)."""
        from app.utils.hour_rates import billable_hours_amount, round_money

        return float(round_money(sum(billable_hours_amount([self.id]).values(), Decimal("0"))))

    @property
    def budget_threshold_exceeded(self):
        return self.is_budget_threshold_exceeded_by(self.budget_consumed_amount) if self.budget_amount else False

    def is_budget_threshold_exceeded_by(self, amount: float) -> bool:
        """``budget_threshold_exceeded`` for an amount already known"""
        if not self.budget_amount:
            return False
        return amount >= float(self.budget_amount) * ((self.budget_threshold_percent or 0) / 100.0)

    def get_entries_by_user(self, user_id=None, start_date=None, end_date=None):
        """Get time entries for this project, optionally filtered by user and date range"""
        from .time_entry import TimeEntry

        query = self.time_entries.filter(TimeEntry.end_time.isnot(None))

        if user_id:
            query = query.filter(TimeEntry.user_id == user_id)

        if start_date:
            query = query.filter(TimeEntry.start_time >= start_date)

        if end_date:
            query = query.filter(TimeEntry.start_time <= end_date)

        return query.order_by(TimeEntry.start_time.desc()).all()

    def get_user_totals(self, start_date=None, end_date=None):
        """Get total hours per user for this project"""
        from .time_entry import TimeEntry
        from .user import User

        query = (
            db.session.query(
                User.id, User.username, User.full_name, db.func.sum(TimeEntry.duration_seconds).label("total_seconds")
            )
            .join(TimeEntry)
            .filter(TimeEntry.project_id == self.id, TimeEntry.end_time.isnot(None))
        )

        if start_date:
            query = query.filter(TimeEntry.start_time >= start_date)

        if end_date:
            query = query.filter(TimeEntry.start_time <= end_date)

        results = query.group_by(User.id, User.username, User.full_name).all()

        return [
            {
                "username": (full_name.strip() if full_name and full_name.strip() else username),
                "total_hours": round(total_seconds / 3600, 2),
            }
            for _id, username, full_name, total_seconds in results
        ]

    def archive(self, user_id=None, reason=None):
        """Archive the project with metadata

        Args:
            user_id: ID of the user archiving the project
            reason: Optional reason for archiving
        """
        self.status = "archived"
        self.archived_at = datetime.utcnow()
        self.archived_by = user_id
        self.archived_reason = reason
        self.updated_at = datetime.utcnow()
        db.session.commit()

    def unarchive(self):
        """Unarchive the project and clear archiving metadata"""
        self.status = "active"
        self.archived_at = None
        self.archived_by = None
        self.archived_reason = None
        self.updated_at = datetime.utcnow()
        db.session.commit()

    def deactivate(self):
        """Mark project as inactive"""
        self.status = "inactive"
        self.updated_at = datetime.utcnow()
        db.session.commit()

    def activate(self):
        """Activate the project"""
        self.status = "active"
        self.updated_at = datetime.utcnow()
        db.session.commit()

    def touch_last_used(self):
        """Mark this project as recently used (timer start or manual entry)."""
        self.last_used_at = datetime.utcnow()

    def is_favorited_by(self, user):
        """Check if this project is favorited by a specific user"""
        from .user import User

        if isinstance(user, int):
            user_id = user
            return self.favorited_by.filter_by(id=user_id).count() > 0
        elif isinstance(user, User):
            return self.favorited_by.filter_by(id=user.id).count() > 0
        return False

    def get_custom_field(self, key, default=None):
        """Get a custom field value"""
        if not self.custom_fields:
            return default
        return self.custom_fields.get(key, default)

    def set_custom_field(self, key, value):
        """Set a custom field value"""
        if self.custom_fields is None:
            self.custom_fields = {}
        self.custom_fields[key] = value
        self.updated_at = datetime.utcnow()

    def remove_custom_field(self, key):
        """Remove a custom field"""
        if self.custom_fields and key in self.custom_fields:
            del self.custom_fields[key]
            self.updated_at = datetime.utcnow()

    def get_rendered_links(self):
        """Get all rendered links from active link templates that match this project's custom fields"""
        from .link_template import LinkTemplate

        if not self.custom_fields:
            return []

        links = []
        templates = LinkTemplate.get_active_templates()

        for template in templates:
            if template.field_key in self.custom_fields:
                field_value = self.custom_fields[template.field_key]
                if field_value:
                    rendered_url = template.render_url(field_value)
                    if rendered_url:
                        links.append(
                            {
                                "name": template.name,
                                "url": rendered_url,
                                "icon": template.icon,
                                "description": template.description,
                            }
                        )

        return links

    def to_dict(self, user=None):
        """Convert project to dictionary for API responses"""
        # Several fields contain the value of the hours: add them up once
        time_amount = self.billable_time_amount
        estimated_cost = time_amount if self.billable else 0.0
        total_billable_costs = self.total_billable_costs
        budget_consumed_amount = time_amount + float(self._budget_costs())
        data = {
            "id": self.id,
            "name": self.name,
            "code": self.code,
            "code_display": self.code_display,
            "client_id": self.client_id,
            "client": self.client,
            "description": self.description,
            "billable": self.billable,
            "hourly_rate": float(self.hourly_rate) if self.hourly_rate else None,
            "billing_ref": self.billing_ref,
            "currency_code": self.currency_code,
            "effective_currency": self.effective_currency,
            "status": self.status,
            "estimated_hours": self.estimated_hours,
            "budget_amount": float(self.budget_amount) if self.budget_amount else None,
            "budget_threshold_percent": self.budget_threshold_percent,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "last_used_at": self.last_used_at.isoformat() if self.last_used_at else None,
            "total_hours": self.total_hours,
            "total_billable_hours": self.total_billable_hours,
            "estimated_cost": estimated_cost or None,
            "budget_consumed_amount": budget_consumed_amount,
            "budget_threshold_exceeded": self.is_budget_threshold_exceeded_by(budget_consumed_amount),
            "total_costs": self.total_costs,
            "total_billable_costs": total_billable_costs,
            "total_project_value": estimated_cost + total_billable_costs,
            "amounts_not_counted": self.amounts_not_counted,
            "custom_fields": self.custom_fields or {},
            # Archiving metadata
            "is_archived": self.is_archived,
            "archived_at": self.archived_at.isoformat() if self.archived_at else None,
            "archived_by": self.archived_by,
            "archived_reason": self.archived_reason,
            "color": self.color,
        }
        # Include favorite status if user is provided
        if user:
            data["is_favorite"] = self.is_favorited_by(user)
        return data
