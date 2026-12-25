"""What a client may see of its own records: the one place that decides it for the portal and its notifications."""

from typing import Dict, FrozenSet, List, Optional

from flask import current_app
from sqlalchemy import String, cast, or_
from sqlalchemy.orm import Query

from app import db
from app.constants import CLIENT_PORTAL_SECTIONS, SETTLED_PAYMENT_STATUSES, InvoiceStatus, PaymentStatus
from app.models import Client, ClientNotification, Invoice, Project
from app.models.client_notification import NotificationType
from app.repositories import InvoiceRepository
from app.services.invoice_time_service import ISSUED_STATUSES
from app.utils.timezone import utc_now_naive

# A draft may still change or be deleted, and a cancelled invoice is not owed: the client sees neither.
CLIENT_VISIBLE_INVOICE_STATUSES = ISSUED_STATUSES

_SECTION_ROUTES = {
    None: (  # always open
        "client_portal.login",
        "client_portal.logout",
        "client_portal.set_password",
        "client_portal.survey_response",
        "client_portal.client_portal_base",
        "client_portal.dashboard",
        "client_portal.dashboard_preferences_get",
        "client_portal.dashboard_preferences_post",
    ),
    "projects": (
        "client_portal.projects",
        "client_portal.project_comments",
        "api_v1_client_portal.portal_list_projects",
    ),
    "invoices": (
        "client_portal.invoices",
        "client_portal.view_invoice",
        "client_portal.invoice_pdf",
        "client_portal.pay_invoice",
        "client_portal.checkout_invoice",
        "client_portal.payment_success",
        "api_v1_client_portal.portal_list_invoices",
        "api_v1_client_portal.portal_get_invoice",
    ),
    "time_entries": ("client_portal.time_entries", "api_v1_client_portal.portal_list_time_entries"),
    "approvals": (
        "client_portal.time_entry_approvals",
        "client_portal.view_approval",
        "client_portal.approve_time_entry",
        "client_portal.reject_time_entry",
        "api_v1_client_portal.portal_approve",
        "api_v1_client_portal.portal_reject",
    ),
    "issues": ("client_portal.issues", "client_portal.new_issue", "client_portal.view_issue"),
    "prepayment": ("client_portal.prepayment",),
    "notifications": (
        "client_portal.notifications",
        "client_portal.mark_notification_read",
        "client_portal.mark_all_notifications_read",
    ),
    "messages": (
        "client_portal.portal_messages",
        "client_portal.portal_send_message",
        "client_portal.portal_poll_messages",
        "client_portal.portal_messages_stream",
        "api_v1_client_portal.portal_list_messages",
        "api_v1_client_portal.portal_post_message",
    ),
    "quotes": (
        "client_portal.quotes",
        "client_portal.view_quote",
        "client_portal.accept_quote",
        "client_portal.sign_quote",
        "client_portal.reject_quote",
    ),
    "documents": (
        "client_portal.documents",
        "client_portal.download_attachment",
        "api_v1_client_portal.portal_list_documents",
    ),
    "reports": ("client_portal.reports",),
    "activity": ("client_portal.activity_feed",),
}
# Section of every route of the portal and of its API. A route that is missing here answers 404.
PORTAL_ROUTES: Dict[str, Optional[str]] = {
    endpoint: section for section, endpoints in _SECTION_ROUTES.items() for endpoint in endpoints
}

# Section that a notification is about; the types that are missing here belong to no section
_NOTICE_SECTIONS = {
    NotificationType.INVOICE_CREATED.value: "invoices",
    NotificationType.INVOICE_PAID.value: "invoices",
    NotificationType.INVOICE_OVERDUE.value: "invoices",
    NotificationType.QUOTE_AVAILABLE.value: "quotes",
    NotificationType.TIME_ENTRY_APPROVAL.value: "approvals",
    NotificationType.PROJECT_MILESTONE.value: "projects",
    NotificationType.PROJECT_STATUS_CHANGE.value: "projects",
    NotificationType.BUDGET_ALERT.value: "projects",
    NotificationType.COMMENT_ADDED.value: "projects",
    NotificationType.FILE_UPLOADED.value: "documents",
}


def visible_invoices(client_id: int) -> Query:
    """Query of the client's invoices that the client may see, in no particular order."""
    return InvoiceRepository().query_by_client(client_id, CLIENT_VISIBLE_INVOICE_STATUSES)


def visible_invoices_by_payment(client_id: int, payment: str = "all") -> Query:
    """The client's visible invoices, the latest first: ``paid``, ``unpaid``, ``overdue``, or all of them."""
    query = visible_invoices(client_id).order_by(Invoice.issue_date.desc(), Invoice.id.desc())
    if payment == "paid":
        return query.filter(Invoice.payment_status.in_(SETTLED_PAYMENT_STATUSES))
    if payment == "unpaid":
        return query.filter(
            Invoice.payment_status.in_([PaymentStatus.UNPAID.value, PaymentStatus.PARTIALLY_PAID.value])
        )
    if payment == "overdue":  # the rule of Invoice.is_overdue
        return query.filter(
            Invoice.status.in_([InvoiceStatus.ISSUED.value, InvoiceStatus.SENT.value, InvoiceStatus.OVERDUE.value]),
            Invoice.payment_status.notin_(SETTLED_PAYMENT_STATUSES),
            Invoice.due_date < utc_now_naive().date(),
        )
    return query


def is_invoice_visible(invoice: Invoice, client_id: int) -> bool:
    """The rule of ``visible_invoices`` for an invoice already loaded."""
    return invoice.client_id == client_id and invoice.status in CLIENT_VISIBLE_INVOICE_STATUSES


def portal_sections(client: Client) -> FrozenSet[str]:
    """Names of the portal sections that are open for the client: its own choice, else the default of the server."""
    choices = client.portal_customization
    default = current_app.config["CLIENT_PORTAL_DEFAULT_SECTIONS"]
    opened = set()
    for name in CLIENT_PORTAL_SECTIONS:
        choice = getattr(choices, f"show_{name}", None)
        if choice or (choice is None and (default is None or name in default)):
            opened.add(name)
    if not client.portal_issues_enabled:
        opened.discard("issues")
    return frozenset(opened)


def time_view(client: Client) -> str:
    """How much of the hours the client sees anywhere in the portal.

    ``all``: all tracked time of its projects, with their rates and budgets; nobody chose anything else.
    ``summary`` and ``detailed``: only hours billed by its issued invoices, see ``ClientTimeService``.
    ``invoices``: the section is closed, so nothing outside the invoices.
    """
    if "time_entries" not in portal_sections(client):
        return "invoices"
    detail = getattr(client.portal_customization, "time_detail", None)
    return detail or current_app.config["CLIENT_PORTAL_DEFAULT_TIME_DETAIL"] or "all"


def visible_projects(client: Client) -> List[Project]:
    """Active projects of the client by name; none when the section is closed."""
    if "projects" not in portal_sections(client):
        return []
    return Project.query.filter_by(client_id=client.id, status="active").order_by(Project.name).all()


def is_notice_visible(client: Client, notification_type: str) -> bool:
    """Whether the client may be told about this: not about a section that is closed for it."""
    if notification_type == NotificationType.BUDGET_ALERT.value and time_view(client) != "all":
        return False
    section = _NOTICE_SECTIONS.get(notification_type)
    return section is None or section in portal_sections(client)


def visible_notifications(client_id: int) -> Query:
    """Query of the client's notifications, without those about something the client may not see (any more)."""
    client = db.session.get(Client, client_id)
    hidden = [kind.value for kind in NotificationType if client and not is_notice_visible(client, kind.value)]
    invoice_id = ClientNotification.extra_data["invoice_id"].as_string()
    visible_ids = visible_invoices(client_id).with_entities(cast(Invoice.id, String))
    return ClientNotification.query.filter(
        ClientNotification.client_id == client_id,
        ClientNotification.type.notin_(hidden),
        or_(invoice_id.is_(None), invoice_id.in_(visible_ids)),
    )
