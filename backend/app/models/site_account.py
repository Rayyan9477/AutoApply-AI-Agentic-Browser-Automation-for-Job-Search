"""ATS site accounts the apply agent created on the user's behalf.

Only metadata lives here. The login email and password are an envelope-encrypted
``CredentialStore`` blob (kind ``ats_account``) referenced by ``credential_ref``; this table
never holds a secret, so it is safe to list and export.
"""

from datetime import datetime

from sqlalchemy import String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TenantMixin, TimestampMixin, UTCDateTime, UUIDPrimaryKeyMixin

SITE_ACCOUNT_STATUSES = ("pending", "active")


class SiteAccount(UUIDPrimaryKeyMixin, TimestampMixin, TenantMixin, Base):
    """One account per (user, scope); scope is the ATS tenant host or registrable domain."""

    __tablename__ = "site_accounts"
    __table_args__ = (UniqueConstraint("user_id", "scope", name="uq_site_account_user_scope"),)

    scope: Mapped[str] = mapped_column(String(255), nullable=False)
    login_email: Mapped[str] = mapped_column(String(254), nullable=False)
    # 'pending' = sign-up submitted but not yet accepted by the site; 'active' = usable.
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    credential_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="ats_account")
    credential_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<SiteAccount(user_id={self.user_id}, scope='{self.scope}', status='{self.status}')>"
        )
