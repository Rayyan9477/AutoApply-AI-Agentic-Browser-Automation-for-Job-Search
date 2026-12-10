"""ATS site accounts for the apply runtime (owner decision 2026-12-07 section 8.4).

The agent may CREATE an account on a career site with a password WE generate. The password is
generated and vaulted (``pending``) BEFORE the run, because browser-use ``sensitive_data`` is
fixed when the Agent is built; the model only ever sees the placeholder NAMES
(``x_account_email`` / ``x_account_password``) and types them with ``type_secret``.

This module is a thin policy layer over :mod:`app.services.site_accounts` (the vault): it never
logs or ``repr``s a secret, never overwrites a pending password implicitly, and never touches an
active account.
"""

from __future__ import annotations

import secrets
import string
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AutoApplyError
from app.core.secrets.credential_store import CredentialStore
from app.services import site_accounts
from app.services.user_prefs import live_apply_enabled

PasswordPolicy = Literal["standard", "alnum"]
AccountMode = Literal["signin", "signup"]

PASSWORD_LENGTH = 20
MIN_PASSWORD_LENGTH = 12
_SYMBOLS = "!@#$%"
# create_pending outcomes that mean "another run vaulted this scope after our read".
_RACE_CODES = frozenset({"SITE_ACCOUNT_PENDING", "SITE_ACCOUNT_EXISTS"})
SECRET_EMAIL = "x_account_email"
SECRET_PASSWORD = "x_account_password"


class LiveApplyNotEnabledError(AutoApplyError):
    """The user has not been granted live browser applies (admin-set entitlement)."""

    status_code = 403

    def __init__(self) -> None:
        super().__init__("Live apply is not enabled for this account.", "LIVE_APPLY_NOT_ENABLED")


def generate_password(policy: PasswordPolicy = "standard", length: int = PASSWORD_LENGTH) -> str:
    """A random password from ``secrets``.

    ``standard``: upper + lower + digit + at least one of ``!@#$%``. ``alnum``: upper + lower +
    digit only (the retry policy for sites that reject symbols).
    """
    if policy not in ("standard", "alnum"):
        raise ValueError(f"unknown password policy: {policy!r}")
    if length < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password length must be at least {MIN_PASSWORD_LENGTH}")
    classes = [string.ascii_uppercase, string.ascii_lowercase, string.digits]
    if policy == "standard":
        classes.append(_SYMBOLS)
    pool = "".join(classes)
    chars = [secrets.choice(c) for c in classes]
    chars += [secrets.choice(pool) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


@dataclass(frozen=True)
class AccountPrep:
    """What the runtime needs for one site account. ``secrets`` feeds ``sensitive_data``."""

    mode: AccountMode
    scope: str
    pending: bool
    secrets: dict[str, str] = field(repr=False)

    def __str__(self) -> str:
        return f"AccountPrep(mode={self.mode}, scope={self.scope}, pending={self.pending})"


def _prep(mode: AccountMode, scope: str, pending: bool, email: str, password: str) -> AccountPrep:
    return AccountPrep(
        mode=mode,
        scope=scope,
        pending=pending,
        secrets={SECRET_EMAIL: email, SECRET_PASSWORD: password},
    )


def _from_existing(scope: str, account: dict[str, str]) -> AccountPrep:
    """Active -> sign in; pending -> the SAME pending credentials as a (re)sign-up."""
    active = account["status"] == "active"
    return _prep(
        "signin" if active else "signup",
        scope,
        not active,
        account["login_email"],
        account["password"],
    )


async def prepare_account(
    db: AsyncSession,
    user_id: str,
    scope: str,
    login_email: str,
    *,
    policy: PasswordPolicy = "standard",
    replace_pending: bool = False,
    store: CredentialStore | None = None,
) -> AccountPrep:
    """Decide sign-in vs sign-up for ``scope`` and return the secrets to type.

    - active account  -> ``signin`` with the vaulted credentials;
    - pending account -> ``signup`` with the SAME pending credentials (``pending=True``): the site
      may already hold an account made with that password, so it is reused, never overwritten
      (``SITE_ACCOUNT_PENDING`` is respected). Only ``replace_pending=True`` regenerates it;
    - nothing vaulted -> a fresh password is generated and vaulted as ``pending`` first.
    """
    scope = site_accounts.normalize_scope(scope)
    existing = await site_accounts.get_account(db, user_id, scope, store=store)
    if existing is not None and (existing["status"] == "active" or not replace_pending):
        return _from_existing(scope, existing)
    password = generate_password(policy)
    try:
        await site_accounts.create_pending(
            db,
            user_id,
            scope,
            login_email,
            password,
            store=store,
            replace=replace_pending,
        )
    except (site_accounts.SiteAccountError, IntegrityError) as exc:
        if isinstance(exc, IntegrityError):
            await db.rollback()  # lost an insert race on uq_site_account_user_scope
        elif exc.code not in _RACE_CODES:
            raise
        # A concurrent prepare for the same scope may have vaulted its password a moment ago and
        # be typing it into the site right now: re-read and use THAT. Only a pending row whose
        # blob is really gone (nothing recoverable to protect) is repaired with ``replace``.
        raced = await site_accounts.get_account(db, user_id, scope, store=store)
        if raced is not None:
            return _from_existing(scope, raced)
        if isinstance(exc, IntegrityError) or exc.code != "SITE_ACCOUNT_PENDING":
            raise
        await site_accounts.create_pending(
            db, user_id, scope, login_email, password, store=store, replace=True
        )
    return _prep("signup", scope, False, login_email, password)


async def activate_account(db: AsyncSession, user_id: str, scope: str) -> None:
    """Mark a pending account active, only after the site accepted the sign-up."""
    await site_accounts.activate(db, user_id, scope)


async def mark_account_used(db: AsyncSession, user_id: str, scope: str) -> None:
    """Record a successful sign-in (no-op when the account does not exist)."""
    await site_accounts.touch_last_used(db, user_id, scope)


async def require_live_apply(db: AsyncSession, user_id: str) -> None:
    """Raise ``LiveApplyNotEnabledError`` unless the user's live-apply entitlement is on.

    Enforcement (calling this before driving a browser) is wired by the runtime (Lane B2).
    """
    if not await live_apply_enabled(db, user_id):
        raise LiveApplyNotEnabledError()
