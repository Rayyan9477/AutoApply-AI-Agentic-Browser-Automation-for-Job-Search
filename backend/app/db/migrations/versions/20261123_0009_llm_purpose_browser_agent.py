"""add 'browser_agent' to llm_purpose enum

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-23 13:00:00.000000+00:00

Browser-use agent runs now record their token spend in ``llm_usage`` (it counts toward the
per-user monthly budget) under the new ``browser_agent`` purpose.

PostgreSQL enforces the enum as a native type, so the value is added with ``ALTER TYPE``.
SQLite stores ``pg_enum`` columns as unconstrained ``VARCHAR`` (membership is validated
Python-side), so no schema change is needed there.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0009"
down_revision: Union[str, None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        # PG 12+ permits ADD VALUE inside a transaction; idempotent on partial state.
        op.execute("ALTER TYPE llm_purpose ADD VALUE IF NOT EXISTS 'browser_agent'")


def downgrade() -> None:
    # Removing a value from a PostgreSQL enum that may be in use is unsupported; no-op.
    pass
