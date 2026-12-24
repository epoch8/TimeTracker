"""Who comes in through OIDC: a person of a client to its portal, a user to the app, or nobody."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional, Sequence

from flask import current_app
from sqlalchemy.exc import IntegrityError

from app import db
from app.constants import CLIENT_PORTAL_MAX_WAITING
from app.models import ClientPortalPerson, User
from app.repositories import ClientPortalPersonRepository
from app.services.external_identity_service import find_linked_user
from app.utils.auth_method import client_sso_enabled


@dataclass(frozen=True)
class SsoDecision:
    """A person to let into the portal of the client, or somebody to treat as a user of the app, or a refusal."""

    person: Optional[ClientPortalPerson] = None
    is_user: bool = False
    reason: str = ""  # of a refusal, for the log only: the person never sees it


class ClientSsoService:
    """Tells the people of clients from users, and puts everybody unknown on the list of those who wait for access."""

    def __init__(self):
        self.people = ClientPortalPersonRepository()

    def decide(
        self, *, issuer: str, subject: str, groups: Optional[Sequence[Any]], email: Any = None, name: Any = None
    ) -> SsoDecision:
        """Decide before any account is created. ``groups`` is None when the provider could not be asked.

        An error is raised, never taken for a yes.
        """
        user = find_linked_user("oidc", issuer, subject)
        is_staff = any(group in (groups or ()) for group in current_app.config["OIDC_STAFF_GROUPS"])
        if not client_sso_enabled():
            return self._decide_without_clients(user, is_staff, issuer, subject)
        if groups is None:
            return SsoDecision(reason="no answer from the userinfo endpoint")
        if user is not None and not user.is_active:
            return SsoDecision(reason=f"linked user account is disabled, user_id={user.id}")

        person = self.people.find(issuer, subject)
        if is_staff:
            return self._decide_for_staff(user, person)
        if user is not None and not user.portal_only:
            if person is not None and person.client_id is not None:
                return SsoDecision(reason=f"linked staff account and a person of a client, user_id={user.id}")
            return SsoDecision(is_user=True)

        person = self._record_visit(person, issuer, subject, email=_email(email), name=_text(name))
        if person.client is None:
            return SsoDecision(reason=f"waits for access, person_id={person.id}")
        if not person.client.portal_open:
            return SsoDecision(reason=f"portal of client {person.client_id} is closed, person_id={person.id}")
        return SsoDecision(person=person)

    def _decide_without_clients(self, user: Optional[User], is_staff: bool, issuer: str, subject: str) -> SsoDecision:
        """Users only, and only of the staff groups if there are any.

        If clients have people, the setting was lost, and a stranger may be one of them.
        """
        if user is not None or is_staff:
            return SsoDecision(is_user=True)
        if current_app.config["OIDC_STAFF_GROUPS"]:
            return SsoDecision(reason="no user account and not in OIDC_STAFF_GROUPS")
        if self.people.find(issuer, subject) is not None or self.people.has_people_of_clients():
            return SsoDecision(reason="clients have people, but OIDC_CLIENT_PORTAL_ENABLED is not set")
        return SsoDecision(is_user=True)

    def _decide_for_staff(self, user: Optional[User], person: Optional[ClientPortalPerson]) -> SsoDecision:
        if user is not None and user.portal_only:
            return SsoDecision(reason=f"portal-only user in a staff group, user_id={user.id}")
        if person is not None and person.client_id is None:  # came before the provider had the group
            self.people.delete_waiting(person.id)
            db.session.commit()
        return SsoDecision(is_user=True)

    def _record_visit(
        self, person: Optional[ClientPortalPerson], issuer: str, subject: str, **shown: Optional[str]
    ) -> ClientPortalPerson:
        """Save what the provider said this time. Somebody new gets a line on the list of those who wait."""
        if person is None:
            person = ClientPortalPerson(issuer=issuer, subject=subject, **shown)
            db.session.add(person)
            try:
                db.session.flush()
                self.people.keep_latest_waiting(CLIENT_PORTAL_MAX_WAITING)
                db.session.commit()
                return person
            except IntegrityError:  # two first visits at the same moment: the other one has made the line
                db.session.rollback()
                person = self.people.find(issuer, subject)
        for column, value in shown.items():
            setattr(person, column, value)
        person.last_seen_at = datetime.utcnow()
        db.session.commit()
        return person


def _text(value: Any) -> Optional[str]:
    """What the provider said, cut to the length of the columns for the email and the name."""
    return value.strip()[:200] or None if isinstance(value, str) else None


def _email(value: Any) -> Optional[str]:
    """An email in full or none at all: without its end it would show another domain."""
    text = _text(value)
    return text if text is None or text == value.strip() else None
