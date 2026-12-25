"""Portal settings of a client: checks and saves what the client page asks for."""

from typing import Any, Collection, Dict, Iterable, List, Tuple

from flask_babel import gettext as _

from app import db
from app.constants import CLIENT_PORTAL_SECTIONS, CLIENT_PORTAL_TIME_DETAILS
from app.models import Client
from app.models.client_portal_customization import ClientPortalCustomization
from app.repositories import ClientRepository, InvoiceRepository, UserRepository
from app.utils.auth_method import client_passwords_allowed, client_sso_enabled
from app.utils.db import safe_commit

MIN_PASSWORD_LENGTH = 8


class ClientPortalAccessService:
    """Opening and closing the portal of one client."""

    def __init__(self):
        self.client_repo = ClientRepository()
        self.user_repo = UserRepository()
        self.invoice_repo = InvoiceRepository()

    def check_settings(self, client: Client, username: str, password: str) -> Dict[str, Any]:
        """Whether an open portal can be saved with this login. The portal needs no login of its own."""
        if not client_passwords_allowed():
            return {"success": True, "message": ""}  # save_settings() leaves the login as it is
        message = ""
        if not username:
            if password:
                message = _("Set a portal username together with the portal password.")
        elif self.client_repo.is_portal_username_taken(username, exclude_id=client.id):
            message = _("This portal username is already in use by another client.")
        elif self.user_repo.is_username_taken(username):
            # The main sign-in form takes both, so one name can't mean two people
            message = _("This portal username belongs to a user. Choose another one.")
        elif password and len(password) < MIN_PASSWORD_LENGTH:
            message = _("Password must be at least 8 characters long.")
        return {"success": not message, "message": message}

    def save_settings(self, client: Client, is_open: bool, username: str, password: str) -> None:
        """Open or close the portal. A closed one keeps its username, not the password. The caller commits.

        Where clients may not use passwords, an open portal keeps the login it has.
        """
        client.portal_enabled = is_open
        if is_open and not client_passwords_allowed():
            return
        if is_open:
            client.portal_username = username or None
        if not is_open or not username:
            client.set_portal_password(None)
        elif password:
            client.set_portal_password(password)

    def save_sections(
        self, client: Client, sections: Iterable[str], time_choice: str, keep: Collection[str] = ()
    ) -> None:
        """Save what an open portal shows; ``time_choice`` is one of ``client_visibility.time_view``.

        Every section is saved, also one left as it was: a changed or lost default of the server then moves nothing.
        ``keep``: sections that the page did not offer, so nobody chose anything about them.
        Only "all" is saved as no choice of its own, so a time detail set for the server later limits this client too.
        The caller commits, and saves ``portal_issues_enabled``.
        """
        if not client.portal_enabled or time_choice not in ("all", "invoices", *CLIENT_PORTAL_TIME_DETAILS):
            return
        choices = client.portal_customization
        if choices is None:
            choices = ClientPortalCustomization(client=client)
            db.session.add(choices)
        opened = {name for name in sections if name != "time_entries"}
        if time_choice != "invoices":
            opened.add("time_entries")
        for name in CLIENT_PORTAL_SECTIONS:
            if name not in keep:
                setattr(choices, f"show_{name}", name in opened)
        choices.time_detail = time_choice if time_choice in CLIENT_PORTAL_TIME_DETAILS else None

    def end_sessions(self, client: Client) -> Dict[str, Any]:
        """Sign everybody out of the portal of a client."""
        client.end_portal_sessions()
        if not safe_commit("client_end_portal_sessions", {"client_id": client.id}):
            message = _("Could not update client due to a database error. Please check server logs.")
            return {"success": False, "message": message}
        return {"success": True, "message": _("Everybody has to sign in to this portal again.")}

    def nobody_can_sign_in(self, client: Client) -> bool:
        """Whether the portal is open but has no password, no people and no user who may open it."""
        if not client.portal_open:
            return False
        if (client.has_portal_access and client_passwords_allowed()) or (client.portal_people and client_sso_enabled()):
            return False
        return not self.user_repo.has_active_portal_user(client.id)

    def other_invoice_emails(self, client: Client) -> List[Tuple[str, int]]:
        """Addresses of open invoices that differ from the client's, each with the number of invoices."""
        return self.invoice_repo.get_other_open_emails(client)
