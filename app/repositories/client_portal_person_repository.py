"""
Repository for people who sign in to the client portal through OIDC.
"""

from datetime import datetime
from typing import List, Optional

from flask_sqlalchemy.pagination import Pagination
from sqlalchemy.orm import joinedload

from app.models import ClientPortalPerson
from app.models.client import new_session_key
from app.repositories.base_repository import BaseRepository


class ClientPortalPersonRepository(BaseRepository[ClientPortalPerson]):
    """Repository for the people of clients and those who wait for access. The caller commits."""

    def __init__(self):
        super().__init__(ClientPortalPerson)

    def find(self, issuer: str, subject: str) -> Optional[ClientPortalPerson]:
        """Get the person with this ID at this provider"""
        return self.model.query.filter_by(issuer=issuer, subject=subject).first()

    def has_people_of_clients(self) -> bool:
        """Whether anybody was given access to the portal of any client"""
        return self.model.query.filter(self.model.client_id.isnot(None)).first() is not None

    def get_of_client(self, client_id: int) -> List[ClientPortalPerson]:
        """Get everybody who may open the portal of this client"""
        return self.model.query.options(joinedload(self.model.client)).filter_by(client_id=client_id).all()

    def paginate_waiting(self, page: int, per_page: int = 20) -> Pagination:
        """One page of those who wait for access, the latest visit first; the last page when there are fewer"""
        last_page = max(1, -(-self.count_waiting() // per_page))
        return self._latest_waiting().paginate(page=min(page, last_page), per_page=per_page, error_out=False)

    def count_waiting(self) -> int:
        """How many people wait for access"""
        return self._waiting().count()

    def give_access(self, person_id: int, client_id: int, user_id: int) -> bool:
        """Give a waiting person access to one portal. False when the person does not wait any more.

        One statement, so that only the first of two administrators succeeds.
        """
        values = {
            "client_id": client_id,
            "granted_by": user_id,
            "granted_at": datetime.utcnow(),
            "portal_session_key": new_session_key(),
        }
        return self._waiting().filter_by(id=person_id).update(values) == 1

    def delete_waiting(self, person_id: int) -> bool:
        """Delete a person who waits for access. False when the person does not wait any more."""
        return self._waiting().filter_by(id=person_id).delete() == 1

    def delete_of_client(self, person_id: int, client_id: int) -> bool:
        """Delete a person of this client. False when there is no such person."""
        return self.model.query.filter_by(id=person_id, client_id=client_id).delete() == 1

    def keep_latest_waiting(self, limit: int) -> None:
        """Delete those who wait and were not seen for longest, above this number"""
        too_many = [person_id for (person_id,) in self._latest_waiting().with_entities(self.model.id).offset(limit)]
        if too_many:
            # Those who were given access a moment ago are no longer waiting
            self._waiting().filter(self.model.id.in_(too_many)).delete()

    def _waiting(self):
        return self.model.query.filter(self.model.client_id.is_(None))

    def _latest_waiting(self):
        return self._waiting().order_by(self.model.last_seen_at.desc(), self.model.id.desc())
