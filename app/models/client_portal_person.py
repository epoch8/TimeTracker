"""People who sign in to the client portal through OIDC, without a user account."""

from datetime import datetime

from app import db

from .client import new_session_key


class ClientPortalPerson(db.Model):
    """Somebody who signed in through OIDC and is not a user: a person of one client, or waiting for access.

    The person is recognized by ``issuer`` and ``subject`` only. The email and the name are what the provider said at
    the last sign-in: they are shown and never compared.
    """

    __tablename__ = "client_portal_people"
    __table_args__ = (
        db.UniqueConstraint("issuer", "subject", name="uq_client_portal_people_issuer_subject"),
        # A page may still show somebody who was deleted: the ID must not go to the next person
        {"sqlite_autoincrement": True},
    )

    id = db.Column(db.Integer, primary_key=True)
    issuer = db.Column(db.String(255), nullable=False)
    subject = db.Column(db.String(255), nullable=False)
    # Empty: waits for access
    client_id = db.Column(
        db.Integer,
        db.ForeignKey("clients.id", name="fk_client_portal_people_client_id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    email = db.Column(db.String(200), nullable=True)
    name = db.Column(db.String(200), nullable=True)
    # A sign-in to the portal carries this value too: it is new with each access, so that no old sign-in comes back
    portal_session_key = db.Column(db.String(43), nullable=False, default=new_session_key)
    first_seen_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    last_seen_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    granted_by = db.Column(
        db.Integer,
        db.ForeignKey("users.id", name="fk_client_portal_people_granted_by", ondelete="SET NULL"),
        nullable=True,
    )
    granted_at = db.Column(db.DateTime, nullable=True)

    # Deleted with the client by the application too: SQLite does not enforce foreign keys and gives an id again
    client = db.relationship(
        "Client", backref=db.backref("portal_people", cascade="all", order_by="ClientPortalPerson.email")
    )

    def __repr__(self) -> str:
        return f"<ClientPortalPerson {self.id} of client {self.client_id}>"
