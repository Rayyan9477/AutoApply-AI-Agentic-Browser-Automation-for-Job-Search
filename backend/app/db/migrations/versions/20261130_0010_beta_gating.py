"""beta gating: terms/age columns, invite_codes, resume parse status, job_search purpose

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-30 09:00:00.000000+00:00
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0010"
down_revision: Union[str, None] = "0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Must run first: ADD VALUE is committed outside the migration transaction, so doing it
    # before any DDL keeps the rest of the upgrade atomic.
    if op.get_bind().dialect.name == "postgresql":
        # ADD VALUE is committed outside the migration transaction.
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE llm_purpose ADD VALUE IF NOT EXISTS 'job_search'")

    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(sa.Column("terms_accepted_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("terms_version", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("age_attested_at", sa.DateTime(), nullable=True))

    with op.batch_alter_table("resumes", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("parse_status", sa.String(length=16), server_default="ok", nullable=False)
        )
        batch_op.add_column(sa.Column("parse_error", sa.Text(), nullable=True))

    op.create_table(
        "invite_codes",
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("max_uses", sa.Integer(), nullable=False),
        sa.Column("used_count", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("created_by", sa.String(length=100), nullable=True),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.Column("bound_email", sa.String(length=254), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code_hash"),
    )

    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(sa.Column("invited_by_code_id", sa.String(length=32), nullable=True))
        batch_op.create_foreign_key(
            "fk_users_invited_by_code_id",
            "invite_codes",
            ["invited_by_code_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_constraint("fk_users_invited_by_code_id", type_="foreignkey")
        batch_op.drop_column("invited_by_code_id")
    op.drop_table("invite_codes")
    with op.batch_alter_table("resumes", schema=None) as batch_op:
        batch_op.drop_column("parse_error")
        batch_op.drop_column("parse_status")
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_column("age_attested_at")
        batch_op.drop_column("terms_version")
        batch_op.drop_column("terms_accepted_at")
    # PostgreSQL cannot drop an enum value; 'job_search' stays in llm_purpose (harmless).
