"""Every route of the client portal and of its API: a new one can't be added without deciding what it shows to whom."""

from typing import Dict, NamedTuple


class RecordRoute(NamedTuple):
    """A route that names a record, in its path or in its query string."""

    record: str  # attribute of ClientRecords with the id, or the ids
    argument: str
    foreign_status: int  # the answer when the record belongs to another client


# Open without signing in
PUBLIC_ROUTES = {
    "client_portal.login",
    "client_portal.logout",
    "client_portal.set_password",
    "client_portal.survey_response",
}

# Lists and forms of the signed-in client
CLIENT_PAGES = {
    "client_portal.client_portal_base",
    "client_portal.dashboard",
    "client_portal.dashboard_preferences_get",
    "client_portal.projects",
    "client_portal.invoices",
    "client_portal.prepayment",
    "client_portal.quotes",
    "client_portal.time_entries",
    "client_portal.issues",
    "client_portal.new_issue",
    "client_portal.time_entry_approvals",
    "client_portal.notifications",
    "client_portal.documents",
    "client_portal.reports",
    "client_portal.activity_feed",
    "client_portal.portal_messages",
    "client_portal.portal_poll_messages",
}

# Pages of one record
RECORD_PAGES: Dict[str, RecordRoute] = {
    "client_portal.view_invoice": RecordRoute("invoice_ids", "invoice_id", 404),
    "client_portal.invoice_pdf": RecordRoute("invoice_ids", "invoice_id", 404),
    "client_portal.pay_invoice": RecordRoute("invoice_ids", "invoice_id", 404),
    "client_portal.checkout_invoice": RecordRoute("invoice_ids", "invoice_id", 404),
    "client_portal.payment_success": RecordRoute("invoice_ids", "invoice_id", 404),
    "client_portal.view_quote": RecordRoute("quote_id", "quote_id", 404),
    "client_portal.view_issue": RecordRoute("issue_id", "issue_id", 404),
    "client_portal.view_approval": RecordRoute("approval_id", "approval_id", 404),
    "client_portal.project_comments": RecordRoute("project_id", "project_id", 404),
}

# POST routes that change one record
RECORD_ACTIONS: Dict[str, RecordRoute] = {
    "client_portal.accept_quote": RecordRoute("quote_id", "quote_id", 404),
    "client_portal.sign_quote": RecordRoute("quote_id", "quote_id", 404),
    "client_portal.reject_quote": RecordRoute("quote_id", "quote_id", 404),
    "client_portal.approve_time_entry": RecordRoute("approval_id", "approval_id", 404),
    "client_portal.reject_time_entry": RecordRoute("approval_id", "approval_id", 404),
    "client_portal.project_comments": RecordRoute("project_id", "project_id", 404),
    "client_portal.mark_notification_read": RecordRoute("notification_id", "notification_id", 302),
}

# POST routes that act for the signed-in client and name no record
CLIENT_ACTIONS = {
    "client_portal.dashboard_preferences_post",
    "client_portal.portal_send_message",
    "client_portal.mark_all_notifications_read",
}

# Files, downloaded with a real file on disk
FILE_ROUTES = {"client_portal.download_attachment"}

# An endless event stream: the messages it sends are those of portal_poll_messages
STREAMS = {"client_portal.portal_messages_stream"}

ALL_ROUTES = (
    PUBLIC_ROUTES | CLIENT_PAGES | set(RECORD_PAGES) | set(RECORD_ACTIONS) | CLIENT_ACTIONS | FILE_ROUTES | STREAMS
)

# The portal API, called with the token of one client: lists, one record, changes of one record, new records
API_PREFIX = "/api/v1/portal"
API_LISTS = {
    "api_v1_client_portal.portal_list_projects",
    "api_v1_client_portal.portal_list_invoices",
    "api_v1_client_portal.portal_list_time_entries",
    "api_v1_client_portal.portal_list_messages",
    "api_v1_client_portal.portal_list_documents",
}
API_RECORDS = {"api_v1_client_portal.portal_get_invoice": RecordRoute("invoice_ids", "invoice_id", 403)}
API_RECORD_ACTIONS = {
    "api_v1_client_portal.portal_approve": RecordRoute("approval_id", "approval_id", 403),
    "api_v1_client_portal.portal_reject": RecordRoute("approval_id", "approval_id", 403),
}
API_CLIENT_ACTIONS = {"api_v1_client_portal.portal_post_message"}

ALL_API_ROUTES = API_LISTS | set(API_RECORDS) | set(API_RECORD_ACTIONS) | API_CLIENT_ACTIONS
