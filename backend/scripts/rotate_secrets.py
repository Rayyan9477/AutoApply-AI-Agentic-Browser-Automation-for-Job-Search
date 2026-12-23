"""Admin CLI: re-wrap every stored credential under the current KEK / scheme.

    python -m scripts.rotate_secrets

Run after prepending a key to ``SECRETS__APP_KEYS`` and BEFORE setting
``SECRETS__REFUSE_LEGACY=true``. Legacy blobs are readable here even when the flag is already on.
Prints only the number of rotated rows (and ``failed=<n>`` to stderr, exit code 1, when some rows
could not be re-wrapped); never a blob or plaintext.
"""

import asyncio
import sys
from typing import Any

from app.core.secrets.credential_store import CredentialStore
from app.core.secrets.factory import get_secrets_provider
from app.db.session import async_session_factory


async def run(*, session_factory: Any = None) -> int:
    factory = session_factory or async_session_factory
    store = CredentialStore(get_secrets_provider(for_rotation=True))
    async with factory() as db:
        rotated = await store.rotate_all(db)
    print(rotated)
    if store.last_failed:
        print(f"failed={store.last_failed}", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
