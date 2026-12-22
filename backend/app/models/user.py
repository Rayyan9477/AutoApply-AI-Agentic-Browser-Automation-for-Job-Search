"""User account model — the tenant root."""

from datetime import datetime

from sqlalchemy import Boolean, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UTCDateTime, UUIDPrimaryKeyMixin


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An authenticated account. Owns all tenant-scoped rows via ``user_id``."""

    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)
    hashed_password: Mapped[str | None] = mapped_column(String(255), nullable=True)
    full_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_superuser: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Soft-delete (D9): hidden immediately; the account-purge cron hard-deletes
    # rows past the grace period (see app/services/account.py).
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    # Beta gating: clickwrap + 18+ attestation (NULL = must re-accept).
    terms_accepted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    email_verified_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    terms_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    age_attested_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    # Which invite admitted this user (audit; SET NULL if the invite row is purged).
    invited_by_code_id: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("invite_codes.id", ondelete="SET NULL"), nullable=True
    )

    def __repr__(self) -> str:
        return f"<User(id={self.id}, email='{self.email}')>"
