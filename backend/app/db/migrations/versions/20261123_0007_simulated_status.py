"""simulated application status

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-23 10:00:00.000000+00:00

Adds the terminal ``simulated`` application status: the worker ran with
``BROWSER__LIVE_APPLY`` off, so nothing was submitted. It is terminal, so the
partial-unique ``uq_app_active_job`` index (0005) is rebuilt to exclude it as well, and a
simulated run never blocks a real application for the same job.

PostgreSQL stores the status as the native ``application_status`` enum, so the value is
added with ``ALTER TYPE``. That runs in an autocommit block because PostgreSQL refuses to
use a new enum value in the same transaction that added it, and the rebuilt index
references it. SQLite stores ``pg_enum`` columns as unconstrained ``VARCHAR``, so only the
index changes there.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: Union[str, None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "uq_app_active_job"
_ACTIVE_V4 = "status NOT IN ('rejected', 'withdrawn', 'failed', 'simulated')"
_ACTIVE_V3 = "status NOT IN ('rejected', 'withdrawn', 'failed')"


def _recreate_index(where: str) -> None:
    op.drop_index(_INDEX, table_name="applications")
    op.create_index(
        _INDEX,
        "applications",
        ["user_id", "job_id"],
        unique=True,
        sqlite_where=sa.text(where),
        postgresql_where=sa.text(where),
    )


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE application_status ADD VALUE IF NOT EXISTS 'simulated'")
    _recreate_index(_ACTIVE_V4)


def downgrade() -> None:
    # Removing a value from a PostgreSQL enum that may be in use is unsupported, so the
    # enum value stays; only the index goes back to the 3-state terminal list.
    _recreate_index(_ACTIVE_V3)
