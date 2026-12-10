"""Bedrock credentials for the isolated child (parent side; spec section 13).

``uid`` level: an STS ``AssumeRole`` session scoped (session policy) to ONE inference profile.
``same_user`` level (dev / Windows bed): the frozen credential-chain credentials. The parent
never sends task-role credentials to a production child. Credentials travel only in the ``init``
line, never in argv, env or logs.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import structlog

from app.core.automation.runtime.contract import ApplyRequest
from app.core.automation.runtime.errors import IsolationUnavailable, TransientApplyError
from app.core.automation.runtime.factory import BedrockCredentials

logger = structlog.get_logger(__name__)

_ROLE_ARN = re.compile(r"^arn:aws:iam::(\d{12}):role/[\w+=,.@/-]+$")
_EXPIRY_MARGIN_S = 120
_TRANSIENT_CODES = {
    "Throttling",
    "ThrottlingException",
    "RequestLimitExceeded",
    "ServiceUnavailable",
    "InternalFailure",
    "RequestTimeout",
}


def session_duration_s(total_timeout_s: int) -> int:
    """STS session length: ``min(3600, max(900, total + 300))`` (role chaining caps at 1 h)."""
    return min(3600, max(900, total_timeout_s + 300))


def session_policy(*, region: str, account: str, model: str) -> str:
    """Packed session policy (<= 2048 chars): InvokeModel on one profile only."""
    profile = f"arn:aws:bedrock:{region}:{account}:inference-profile/{model}"
    doc = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "Profile",
                "Effect": "Allow",
                "Action": "bedrock:InvokeModel",
                "Resource": profile,
            },
            {
                "Sid": "ModelViaProfile",
                "Effect": "Allow",
                "Action": "bedrock:InvokeModel",
                "Resource": "arn:aws:bedrock:*::foundation-model/*",
                "Condition": {"StringEquals": {"bedrock:InferenceProfileArn": profile}},
            },
            {
                "Sid": "Project",
                "Effect": "Allow",
                "Action": "bedrock:InvokeModel",
                "Resource": f"arn:aws:bedrock:{region}:{account}:project/*",
            },
        ],
    }
    return json.dumps(doc, separators=(",", ":"))


class CredentialBroker:
    """Issues the child's Bedrock credentials (``issue`` is called before the child is spawned)."""

    def __init__(
        self,
        *,
        level: str,
        environment: str,
        region: str,
        role_arn: str,
        sts_factory: Callable[[str], Any] | None = None,
        chain_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._level = level
        self._environment = environment
        self._region = region
        self._role_arn = role_arn
        self._sts_factory = sts_factory
        self._chain_factory = chain_factory
        if level == "same_user" and environment == "production":
            raise IsolationUnavailable("same-user isolation is forbidden in production")

    async def issue(self, req: ApplyRequest) -> BedrockCredentials:
        if self._level == "uid":
            creds = await self._assume(req)
        else:
            creds = await asyncio.to_thread(self._chain)
        if creds.expires_at is not None and creds.expires_at < (
            time.time() + req.total_timeout_s + _EXPIRY_MARGIN_S
        ):
            raise TransientApplyError("Bedrock credentials are temporarily unavailable")
        return creds

    # -- uid level -------------------------------------------------------------------------

    async def _assume(self, req: ApplyRequest) -> BedrockCredentials:
        match = _ROLE_ARN.match(self._role_arn or "")
        if match is None:
            raise IsolationUnavailable("the engine Bedrock role is not configured")
        policy = session_policy(region=req.region, account=match.group(1), model=req.model)
        kwargs = {
            "RoleArn": self._role_arn,
            "RoleSessionName": f"aa-{req.run_id[:32]}",
            "DurationSeconds": session_duration_s(req.total_timeout_s),
            "Policy": policy,
        }

        def call() -> Any:
            sts = self._make_sts(req.region)
            return sts.assume_role(**kwargs)

        try:
            resp = await asyncio.to_thread(call)
        except Exception as exc:
            code = _error_code(exc)
            if code in _TRANSIENT_CODES or isinstance(exc, ConnectionError | TimeoutError):
                raise TransientApplyError(
                    "Bedrock credentials are temporarily unavailable"
                ) from None
            logger.warning("engine_child.sts_failed", code=code or type(exc).__name__)
            raise IsolationUnavailable(
                "the engine Bedrock credentials could not be issued"
            ) from None
        c = resp["Credentials"]
        exp = c.get("Expiration")
        return BedrockCredentials(
            access_key_id=c["AccessKeyId"],
            secret_access_key=c["SecretAccessKey"],
            session_token=c.get("SessionToken"),
            expires_at=exp.timestamp() if hasattr(exp, "timestamp") else None,
        )

    def _make_sts(self, region: str) -> Any:
        if self._sts_factory is not None:
            return self._sts_factory(region)
        import boto3  # type: ignore[import-untyped]  # lazy: uid level only

        return boto3.client("sts", region_name=region)

    # -- same_user level -------------------------------------------------------------------

    def _chain(self) -> BedrockCredentials:
        if self._chain_factory is not None:
            creds = self._chain_factory()
        else:
            import botocore.session  # type: ignore[import-untyped]

            creds = botocore.session.get_session().get_credentials()
        if creds is None:
            raise IsolationUnavailable("no AWS credentials are available for the engine")
        frozen = creds.get_frozen_credentials()
        expiry = getattr(creds, "_expiry_time", None)
        return BedrockCredentials(
            access_key_id=frozen.access_key,
            secret_access_key=frozen.secret_key,
            session_token=frozen.token,
            expires_at=expiry.timestamp() if isinstance(expiry, datetime) else None,
        )


def _error_code(exc: BaseException) -> str:
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        return str(resp.get("Error", {}).get("Code", ""))
    return ""
