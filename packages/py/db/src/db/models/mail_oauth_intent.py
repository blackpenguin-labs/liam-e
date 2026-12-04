"""A pending mail OAuth sign-in, consumed once by its callback.

``state_digest`` is the SHA-256 of the random ``state`` sent to the provider; the state itself is
never stored. ``encrypted_verifier`` is the PKCE code verifier, encrypted by ``api.mail.crypto``.
``account_id`` names the account a reconnect renews (a plain string reference, no foreign key).
"""

from datetime import datetime

from sqlalchemy import Column, Text
from sqlmodel import Field, SQLModel

from db.models._common import utc_datetime_column


class MailOAuthIntent(SQLModel, table=True):
    __tablename__ = "mail_oauth_intent"

    state_digest: str = Field(primary_key=True)
    provider: str
    redirect_uri: str = Field(sa_column=Column(Text, nullable=False))
    account_id: str | None = None
    encrypted_verifier: str = Field(repr=False, sa_column=Column(Text, nullable=False))
    expires_at: datetime = Field(sa_column=utc_datetime_column(nullable=False, index=True))
