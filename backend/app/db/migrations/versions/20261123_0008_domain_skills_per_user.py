"""per-user domain skills

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-23 12:00:00.000000+00:00

``domain_skills`` was a global table injected into every user's agent prompt, a
cross-tenant prompt-injection and privacy channel. It becomes per-user (``user_id`` NOT
NULL, FK CASCADE, unique per user/domain/version).

Existing rows have no attributable owner (``run_trajectories.skills_used`` records
consumers, not authors) and live runs have never produced meaningful data, so they are
DELETED rather than backfilled. Back the table up first on a live database:
``SELECT count(*) FROM domain_skills``.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: Union[str, None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _clear_skills() -> None:
    # Child first (SQLite has no FK pragma here), then drop dangling ids on trajectories.
    op.execute(sa.text("DELETE FROM skill_feedback"))
    op.execute(sa.text("DELETE FROM domain_skills"))
    trajectories = sa.table("run_trajectories", sa.column("skills_used", sa.JSON()))
    op.execute(sa.update(trajectories).values(skills_used=[]))


def upgrade() -> None:
    _clear_skills()
    with op.batch_alter_table("domain_skills") as batch:
        batch.drop_constraint("uq_domain_skill_version", type_="unique")
        batch.drop_index("ix_domain_skill_domain_status")
        # Table is empty, so NOT NULL needs no server default on either dialect.
        batch.add_column(sa.Column("user_id", sa.String(32), nullable=False))
        batch.create_foreign_key(
            "fk_domain_skills_user_id_users", "users", ["user_id"], ["id"], ondelete="CASCADE"
        )
        batch.create_index("ix_domain_skills_user_id", ["user_id"])
        batch.create_index("ix_domain_skill_user_domain_status", ["user_id", "domain", "status"])
        batch.create_unique_constraint(
            "uq_domain_skill_user_version", ["user_id", "domain", "version"]
        )


def downgrade() -> None:
    # Per-user rows would violate the restored global unique, so they are discarded.
    _clear_skills()
    with op.batch_alter_table("domain_skills") as batch:
        batch.drop_constraint("uq_domain_skill_user_version", type_="unique")
        batch.drop_index("ix_domain_skill_user_domain_status")
        batch.drop_index("ix_domain_skills_user_id")
        batch.drop_constraint("fk_domain_skills_user_id_users", type_="foreignkey")
        batch.drop_column("user_id")
        batch.create_index("ix_domain_skill_domain_status", ["domain", "status"])
        batch.create_unique_constraint("uq_domain_skill_version", ["domain", "version"])
