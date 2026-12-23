"""Admin CLI: mint beta invite codes.

    python -m scripts.create_invites --count 5 --uses 1 --expires-days 14 [--email a@b.c]

Plaintext codes are printed once (one per line) and never stored or logged; only SHA-256
hashes are persisted.

Hash mode (used by infra/scripts/create-invites.sh so plaintext never reaches CloudWatch):

    python -m scripts.create_invites --code-hash <64 hex> [--code-hash <64 hex> ...]

creates one invite per precomputed SHA-256 hash and prints only the row ids.
"""

import argparse
import asyncio
import re
import sys

from app.db.session import async_session_factory
from app.services import invites

_HEX64 = re.compile(r"[0-9a-fA-F]{64}")


def _hash_arg(value: str) -> str:
    if not _HEX64.fullmatch(value):
        raise argparse.ArgumentTypeError("must be a 64-character hex SHA-256 digest")
    return value.lower()


async def run(
    *,
    count: int,
    uses: int,
    expires_days: int | None,
    email: str | None,
    label: str | None = None,
    code_hashes: list[str] | None = None,
) -> int:
    if code_hashes:
        async with async_session_factory() as db:
            ids = []
            for h in code_hashes:
                row, _ = await invites.create_invite(
                    db,
                    label=label,
                    bound_email=email,
                    max_uses=uses,
                    ttl_days=expires_days,
                    created_by="cli",
                    code_hash=h,
                )
                ids.append(row.id)
            await db.commit()
        for invite_id in ids:
            print(invite_id)
        return 0
    codes: list[str] = []
    async with async_session_factory() as db:
        for _ in range(count):
            _, code = await invites.create_invite(
                db,
                label=label,
                bound_email=email,
                max_uses=uses,
                ttl_days=expires_days,
                created_by="cli",
            )
            codes.append(code)
        await db.commit()
    for code in codes:
        print(code)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Create beta invite codes")
    p.add_argument("--count", type=int, default=1)
    p.add_argument("--uses", type=int, default=1)
    p.add_argument("--expires-days", type=int, default=14, help="0 = never expires")
    p.add_argument("--email", default=None, help="bind the invite to one email address")
    p.add_argument("--label", default=None)
    p.add_argument(
        "--code-hash",
        dest="code_hashes",
        action="append",
        type=_hash_arg,
        default=None,
        help="repeatable; create an invite from a precomputed SHA-256 hex digest (prints ids only)",
    )
    a = p.parse_args(argv)
    if a.count < 1 or a.uses < 1:
        p.error("--count and --uses must be >= 1")
    return asyncio.run(
        run(
            count=a.count,
            uses=a.uses,
            expires_days=a.expires_days or None,
            email=a.email,
            label=a.label,
            code_hashes=a.code_hashes,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
