"""applications.user_notes: user-authored notes separate from system notes

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-01 12:00:00.000000+00:00

``notes`` is now system-only (worker/reaper failure, simulated and owner-deleted notes);
``user_notes`` holds what the user typed. Existing rows are backfilled from ``notes`` unless
the row is FAILED/SIMULATED (its note is a system failure/simulation text) or the note is
one of the known system constants.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0012"
down_revision: Union[str, None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Copies of services.reaper.REAPED_NOTE / workers.tasks.OWNER_DELETED_NOTE / SIMULATED_NOTE
# (migrations must not import app code, which can change later).
_SYSTEM_NOTES = (
    "Worker lost while applying (reaped)",
    "Account deleted; application withdrawn",
    "Simulated run: live apply is off (BROWSER__LIVE_APPLY=false); nothing was submitted.",
)
# Prefixes of the worker's failure notes (workers.tasks._mark_failed callers). A user can move
# a FAILED row to APPLIED/WITHDRAWN without the note being cleared, so status alone is not enough.
_SYSTEM_PREFIXES = (
    "Apply failed%",
    "Apply cancelled%",
    "LLM budget reached%",
    "ATS score % below threshold %",
)


def upgrade() -> None:
    with op.batch_alter_table("applications", schema=None) as batch_op:
        batch_op.add_column(sa.Column("user_notes", sa.Text(), nullable=True))

    applications = sa.table(
        "applications",
        sa.column("notes", sa.Text()),
        sa.column("user_notes", sa.Text()),
        sa.column("status", sa.String()),
    )
    op.execute(
        applications.update()
        .where(
            applications.c.notes.is_not(None),
            sa.cast(applications.c.status, sa.String()).not_in(["failed", "simulated"]),
            applications.c.notes.not_in(_SYSTEM_NOTES),
            *[applications.c.notes.not_like(p) for p in _SYSTEM_PREFIXES],
        )
        # MOVE (not copy): ``notes`` is system-only from here on.
        .values(user_notes=applications.c.notes, notes=None)
    )


def downgrade() -> None:
    # 0011 code reads user text from ``notes``: restore it before dropping the column.
    applications = sa.table(
        "applications",
        sa.column("notes", sa.Text()),
        sa.column("user_notes", sa.Text()),
        sa.column("status", sa.String()),
    )
    op.execute(
        applications.update()
        .where(
            applications.c.user_notes.is_not(None),
            sa.cast(applications.c.status, sa.String()).not_in(["failed", "simulated"]),
        )
        .values(notes=applications.c.user_notes)
    )
    with op.batch_alter_table("applications", schema=None) as batch_op:
        batch_op.drop_column("user_notes")
