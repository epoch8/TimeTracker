"""
Client Notification Service
Handles notifications for client portal users
"""

import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import or_

from app import db
from app.models import Client, Contact
from app.models.client_notification import ClientNotification, ClientNotificationPreferences, NotificationType
from app.services.client_portal_people_service import emit_to_portal
from app.services.client_visibility import is_notice_visible, portal_sections, visible_invoices, visible_notifications
from app.utils.email import send_template_email
from app.utils.timezone import now_in_app_timezone

logger = logging.getLogger(__name__)


class ClientNotificationService:
    """Service for managing client notifications"""

    def create_notification(
        self,
        client_id: int,
        notification_type: str,
        title: str,
        message: str,
        link_url: Optional[str] = None,
        link_text: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        send_email: bool = True,
    ) -> Optional[ClientNotification]:
        """Create a notification for a client; None when it is about a section that is closed for the client"""
        client = db.session.get(Client, client_id)
        if client is None or not is_notice_visible(client, notification_type):
            return None
        notification = ClientNotification(
            client_id=client_id,
            type=notification_type,
            title=title,
            message=message,
            link_url=link_url,
            link_text=link_text,
            extra_data=metadata or {},
        )
        db.session.add(notification)
        db.session.commit()
        self._deliver(notification, send_email)
        return notification

    def _deliver(self, notification: ClientNotification, send_email: bool = True) -> None:
        """Show a saved notification in the open portal and send it by email"""
        client = db.session.get(Client, notification.client_id)
        if client.portal_open and "notifications" in portal_sections(client):
            self._show_live(notification)

        # Send email if enabled
        if send_email:
            try:
                self._send_email_notification(notification)
            except Exception as e:
                logger.error(f"Failed to send email notification: {e}", exc_info=True)

    def _show_live(self, notification: ClientNotification) -> None:
        """Show a notification in the pages of the portal that are open now"""
        client_id = notification.client_id

        # Real-time: emit to client portal room
        try:
            emit_to_portal(
                client_id,
                "client_notification",
                {
                    "id": notification.id,
                    "type": notification.type,
                    "title": notification.title,
                    "message": notification.message,
                    "link_url": notification.link_url,
                    "link_text": notification.link_text,
                },
            )
            emit_to_portal(
                client_id,
                "portal_refresh",
                {
                    "title": notification.title,
                    "message": notification.message,
                    "type": notification.type,
                    "reload": notification.type
                    in {
                        "invoice_created",
                        "invoice_paid",
                        "invoice_overdue",
                        "budget_alert",
                        "time_entry_approval",
                        "quote_available",
                        "project_milestone",
                    },
                },
            )
        except Exception as e:
            logger.debug("SocketIO emit for client notification skipped: %s", e)

    def notify_invoice_created(self, invoice_id: int, client_id: int):
        """Notify client about an issued invoice, once per invoice.

        A notification that the client already has about the draft is renewed with the final number and amount
        instead of adding a second one. The key "issued" in the metadata marks a notification sent at the issue.
        """
        try:
            notification = self._save_invoice_notification(invoice_id, client_id)
            db.session.commit()  # on every path: it also gives the lock of the invoice back
        except Exception:
            db.session.rollback()
            raise
        if notification is not None:
            self._deliver(notification)
        return notification

    def _save_invoice_notification(self, invoice_id: int, client_id: int) -> Optional[ClientNotification]:
        """The new or renewed notification, not committed; None when there is nothing to tell"""
        from app.models import Invoice

        client = db.session.get(Client, client_id)
        if client is None or not is_notice_visible(client, NotificationType.INVOICE_CREATED.value):
            return None

        # Two requests may issue the same draft: the second waits here and then finds the notification of the
        # first. Only the id is selected, because PostgreSQL can't lock the outer join of the invoice's template.
        locked = visible_invoices(client_id).filter(Invoice.id == invoice_id).with_entities(Invoice.id)
        if locked.with_for_update().first() is None:
            # A draft: the client is told when it is issued (see billing_entities.send_issue_notifications)
            return None
        invoice = db.session.get(Invoice, invoice_id, populate_existing=True)

        link_url = f"/client-portal/invoices/{invoice_id}"
        told = (
            ClientNotification.query.filter_by(client_id=client_id, type=NotificationType.INVOICE_CREATED.value)
            .filter(
                or_(
                    ClientNotification.link_url == link_url,
                    ClientNotification.extra_data["invoice_id"].as_string() == str(invoice_id),
                )
            )
            .order_by(ClientNotification.id.desc())
            .first()
        )
        if told is None:
            told = ClientNotification(client_id=client_id, type=NotificationType.INVOICE_CREATED.value)
        elif (told.extra_data or {}).get("issued"):
            return None

        told.title = f"New Invoice: {invoice.display_number}"
        told.message = f"A new invoice has been created for {invoice.total_amount} {invoice.currency_code}."
        told.link_url, told.link_text = link_url, "View Invoice"
        told.extra_data = {"invoice_id": invoice_id, "issued": True}
        told.is_read, told.read_at, told.created_at = False, None, now_in_app_timezone()
        db.session.add(told)
        return told

    def notify_invoice_paid(self, invoice_id: int, client_id: int, amount: float):
        """Notify client about invoice payment"""
        from app.models import Invoice

        invoice = Invoice.query.get(invoice_id)
        if not invoice:
            return

        notification = self.create_notification(
            client_id=client_id,
            notification_type=NotificationType.INVOICE_PAID.value,
            title=f"Invoice Paid: {invoice.display_number}",
            message=f"Payment of {amount} {invoice.currency_code} has been received for invoice {invoice.display_number}.",
            link_url=f"/client-portal/invoices/{invoice_id}",
            link_text="View Invoice",
            metadata={"invoice_id": invoice_id, "amount": amount},
        )
        return notification

    def notify_invoice_overdue(self, invoice_id: int, client_id: int, days_overdue: int):
        """Notify client about overdue invoice"""
        from app.models import Invoice

        invoice = Invoice.query.get(invoice_id)
        if not invoice:
            return

        notification = self.create_notification(
            client_id=client_id,
            notification_type=NotificationType.INVOICE_OVERDUE.value,
            title=f"Overdue Invoice: {invoice.display_number}",
            message=f"Invoice {invoice.display_number} is {days_overdue} days overdue. Amount: {invoice.outstanding_amount} {invoice.currency_code}.",
            link_url=f"/client-portal/invoices/{invoice_id}",
            link_text="View Invoice",
            metadata={"invoice_id": invoice_id, "days_overdue": days_overdue},
        )
        return notification

    def notify_time_entry_approval(self, approval_id: int, client_id: int):
        """Notify client about time entry approval request"""
        from app.models.client_time_approval import ClientTimeApproval

        approval = ClientTimeApproval.query.get(approval_id)
        if not approval or not approval.time_entry:
            return

        notification = self.create_notification(
            client_id=client_id,
            notification_type=NotificationType.TIME_ENTRY_APPROVAL.value,
            title="Time Entry Approval Requested",
            message=f"A time entry for {approval.time_entry.project.name if approval.time_entry.project else 'project'} requires your approval.",
            link_url=f"/client-portal/approvals/{approval_id}",
            link_text="Review Approval",
            metadata={"approval_id": approval_id, "time_entry_id": approval.time_entry_id},
        )
        return notification

    def notify_quote_available(self, quote_id: int, client_id: int):
        """Notify client about a quote it can open, once per quote"""
        from app.models import Quote

        quote = Quote.query.get(quote_id)
        if not quote or not quote.visible_to_client:
            return
        link_url = f"/client-portal/quotes/{quote_id}"
        already_notified = ClientNotification.query.filter_by(
            client_id=client_id, type=NotificationType.QUOTE_AVAILABLE.value, link_url=link_url
        ).first()
        if already_notified:
            return

        notification = self.create_notification(
            client_id=client_id,
            notification_type=NotificationType.QUOTE_AVAILABLE.value,
            title=f"New Quote: {quote.quote_number}",
            message=f"A new quote has been created for {quote.total_amount} {quote.currency_code}.",
            link_url=link_url,
            link_text="View Quote",
            metadata={"quote_id": quote_id},
        )
        return notification

    def notify_project_milestone(self, project_id: int, client_id: int, milestone_name: str):
        """Notify client about project milestone"""
        from app.models import Project

        project = Project.query.get(project_id)
        if not project:
            return

        notification = self.create_notification(
            client_id=client_id,
            notification_type=NotificationType.PROJECT_MILESTONE.value,
            title=f"Milestone Reached: {milestone_name}",
            message=f"Project {project.name} has reached the milestone: {milestone_name}.",
            link_url=f"/client-portal/projects",
            link_text="View Projects",
            metadata={"project_id": project_id, "milestone": milestone_name},
        )
        return notification

    def notify_budget_alert(self, project_id: int, client_id: int, budget_percentage: float):
        """Notify client about budget threshold"""
        from app.models import Project

        project = Project.query.get(project_id)
        if not project:
            return

        notification = self.create_notification(
            client_id=client_id,
            notification_type=NotificationType.BUDGET_ALERT.value,
            title=f"Budget Alert: {project.name}",
            message=f"Project {project.name} has reached {budget_percentage:.0f}% of its budget.",
            link_url=f"/client-portal/projects",
            link_text="View Project",
            metadata={"project_id": project_id, "budget_percentage": budget_percentage},
        )
        return notification

    def _send_email_notification(self, notification: ClientNotification):
        """Send email notification to client contacts"""
        # Get notification preferences
        prefs = ClientNotificationPreferences.query.filter_by(client_id=notification.client_id).first()
        if not prefs or not prefs.email_enabled:
            return

        # Check if email is enabled for this notification type
        try:
            notif_type = NotificationType(notification.type)
            if not prefs.should_send_email(notif_type):
                return
        except ValueError:
            # Unknown notification type, default to sending
            pass

        # Get client contacts
        contacts = Contact.query.filter_by(client_id=notification.client_id, is_active=True).all()
        if not contacts:
            return

        # Resolve relative portal paths to absolute URLs for mail clients
        absolute_link_url = self._absolutize_link(notification.link_url)

        # Send email to all active contacts
        for contact in contacts:
            if contact.email:
                try:
                    send_template_email(
                        to=contact.email,
                        subject=notification.title,
                        template="email/client_notification.html",
                        notification=notification,
                        contact=contact,
                        absolute_link_url=absolute_link_url,
                    )
                except Exception as e:
                    logger.error(f"Failed to send notification email to {contact.email}: {e}", exc_info=True)

    @staticmethod
    def _absolutize_link(link_url: Optional[str]) -> Optional[str]:
        """Turn a portal-relative path into an absolute URL for outbound email."""
        if not link_url:
            return None
        if re.match(r"^https?://", link_url, re.IGNORECASE):
            return link_url
        from app.utils.urls import get_app_base_url

        base = get_app_base_url() or ""
        if not base:
            return link_url
        return base.rstrip("/") + "/" + link_url.lstrip("/")

    def mark_as_read(self, notification_id: int, client_id: int) -> bool:
        """Mark a notification as read"""
        notification = visible_notifications(client_id).filter_by(id=notification_id).first()
        if not notification:
            return False

        notification.mark_as_read()
        return True

    def mark_all_as_read(self, client_id: int) -> int:
        """Mark all notifications as read for a client"""
        count = (
            visible_notifications(client_id)
            .filter_by(is_read=False)
            .update({"is_read": True, "read_at": datetime.utcnow()})
        )
        db.session.commit()
        return count

    def get_unread_count(self, client_id: int) -> int:
        """Get unread notification count"""
        return visible_notifications(client_id).filter_by(is_read=False).count()

    def get_notifications(self, client_id: int, limit: int = 50, unread_only: bool = False) -> List[ClientNotification]:
        """Get notifications for a client"""
        query = visible_notifications(client_id)
        if unread_only:
            query = query.filter_by(is_read=False)
        return query.order_by(ClientNotification.created_at.desc()).limit(limit).all()
