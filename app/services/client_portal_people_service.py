"""People who sign in to client portals through OIDC: who waits for access, who has it, and what they are told live."""

from typing import Any, Dict, List

from flask_babel import gettext as _
from flask_sqlalchemy.pagination import Pagination

from app.models import Client, User
from app.repositories import ClientPortalPersonRepository
from app.utils.auth_method import client_sso_enabled
from app.utils.client_portal_session import person_room
from app.utils.db import safe_commit
from app.utils.permissions import user_can_edit_client
from app.utils.scope_filter import get_active_clients_for_user


class ClientPortalPeopleService:
    """Giving and taking away access to client portals. Who may do it is checked by the caller."""

    def __init__(self):
        self.people = ClientPortalPersonRepository()

    def get_waiting(self, page: int) -> Pagination:
        """One page of those who signed in and wait for access, the latest visit first."""
        return self.people.paginate_waiting(page)

    def count_waiting(self) -> int:
        """How many people wait for access."""
        return self.people.count_waiting()

    def clients_to_choose(self, user: User) -> List[Client]:
        """Clients with an open portal that this user may edit."""
        return [
            client
            for client in get_active_clients_for_user(user)
            if client.portal_open and user_can_edit_client(user, client)
        ]

    def give_access(self, person_id: int, client: Client, user_id: int) -> Dict[str, Any]:
        """Let a waiting person into the portal of a client. Of two administrators only the first succeeds."""
        if not client_sso_enabled():
            return _failure(_("Clients cannot sign in through OIDC: OIDC_CLIENT_PORTAL_ENABLED is not set."))
        if not client.portal_open:
            return _failure(_("Client portal is not enabled for this client."))
        name = client.name
        if not self.people.give_access(person_id, client.id, user_id):
            return self._not_waiting()
        message = _("Access given. From the next sign-in the person sees the portal of %(client)s.", client=name)
        return self._save("client_portal_give_access", message)

    def dismiss(self, person_id: int) -> Dict[str, Any]:
        """Take a waiting person off the list. Another visit puts the person back."""
        if not self.people.delete_waiting(person_id):
            return self._not_waiting()
        return self._save("client_portal_dismiss_person", _("The request was dismissed."))

    def remove(self, person_id: int, client: Client) -> Dict[str, Any]:
        """Take the access to the portal of this client away, also from a portal that the person has open."""
        if not self.people.delete_of_client(person_id, client.id):
            return _failure(_("This person is not on the list of this client any more."))
        return self._save("client_portal_remove_person", _("The person can no longer open this portal."))

    @staticmethod
    def _not_waiting() -> Dict[str, Any]:
        return _failure(
            _("This person is not waiting any more: somebody else has given access or dismissed the request.")
        )

    @staticmethod
    def _save(action: str, message: str) -> Dict[str, Any]:
        if not safe_commit(action):
            return _failure(_("Could not update client due to a database error. Please check server logs."))
        return {"success": True, "message": message}


def _failure(message: str) -> Dict[str, Any]:
    return {"success": False, "message": message}


def emit_to_portal(client_id: int, event: str, payload: Dict[str, Any]) -> None:
    """Send a live event to every page of the portal of a client that is open now.

    People who came through OIDC have rooms of their own, so nobody removed since then is told anything.
    """
    from app import socketio

    socketio.emit(event, payload, room=f"client_portal_{client_id}")
    if not client_sso_enabled():
        return
    for person in ClientPortalPersonRepository().get_of_client(client_id):
        socketio.emit(event, payload, room=person_room(person))
