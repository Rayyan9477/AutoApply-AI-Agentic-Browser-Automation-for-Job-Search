"""live apply: evidence columns, new statuses/failure classes, site_accounts

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-07 10:00:00.000000+00:00

* ``application_status`` + ``unconfirmed``; ``failure_class`` + 10 live-apply classes;
  ``skill_status`` + ``candidate``. PostgreSQL adds them with ``ALTER TYPE`` in an autocommit
  block (a new value cannot be used in the transaction that added it). SQLite stores
  ``pg_enum`` columns as unconstrained VARCHAR, so nothing changes there.
* ``applications``: ``confirmation_id``, ``outcome``, ``submission_evidence``.
* ``run_trajectories``: signals/evidence/outcome/ats_family/host/history_key/failure_class/
  stop_reason; ``run_verdicts.source``; ``domain_skills.source_run_id``/``scope``.
* ``user_settings``: ``application_answers`` (JSON) and ``live_apply_enabled`` (default false).
* ``run_verdicts.run_id`` and ``run_diagnoses.run_id`` become UNIQUE: legacy duplicates are
  removed first (the newest row per run is kept).
* New tenant table ``site_accounts`` (metadata only; the password is a CredentialStore blob).

Downgrade drops the additions. PostgreSQL cannot remove enum values, so they stay, but rows
that hold one of them are remapped to a value the 0012 code understands.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0013"
down_revision: Union[str, None] = "0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_FAILURE_CLASSES_OLD = (
    "login_failed",
    "session_expired",
    "captcha_wall",
    "twofa_required",
    "antibot_block",
    "dom_drift",
    "field_missing",
    "agent_offtrack",
    "loop",
    "llm_error",
    "timeout",
    "rate_limited",
    "unknown",
)
_FAILURE_CLASSES_NEW = (
    "max_steps",
    "domain_blocked",
    "posting_closed",
    "account_required",
    "upload_failed",
    "question_unanswered",
    "budget_exceeded",
    "submit_unconfirmed",
    "submit_rejected",
    "infra_error",
)
_ALL_FAILURE_CLASSES = _FAILURE_CLASSES_OLD + _FAILURE_CLASSES_NEW

_NOW = sa.text("(CURRENT_TIMESTAMP)")


def _is_pg() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _dedupe(table: str) -> None:
    """Delete all but the newest row per ``run_id`` (ties broken by id)."""
    op.execute(
        sa.text(
            f"DELETE FROM {table} WHERE EXISTS ("  # noqa: S608 - constant table names
            f"SELECT 1 FROM {table} v2 WHERE v2.run_id = {table}.run_id AND ("
            f"v2.created_at > {table}.created_at OR "
            f"(v2.created_at = {table}.created_at AND v2.id > {table}.id)))"
        )
    )


def _make_run_id_unique(table: str, unique: bool) -> None:
    index = f"ix_{table}_run_id"
    op.drop_index(index, table_name=table)
    op.create_index(index, table, ["run_id"], unique=unique)


def upgrade() -> None:
    if _is_pg():
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE application_status ADD VALUE IF NOT EXISTS 'unconfirmed'")
            for value in _FAILURE_CLASSES_NEW:
                op.execute(f"ALTER TYPE failure_class ADD VALUE IF NOT EXISTS '{value}'")
            op.execute("ALTER TYPE skill_status ADD VALUE IF NOT EXISTS 'candidate'")

    with op.batch_alter_table("applications", schema=None) as batch_op:
        batch_op.add_column(sa.Column("confirmation_id", sa.String(length=200), nullable=True))
        batch_op.add_column(sa.Column("outcome", sa.String(length=40), nullable=True))
        batch_op.add_column(sa.Column("submission_evidence", sa.JSON(), nullable=True))

    with op.batch_alter_table("run_trajectories", schema=None) as batch_op:
        batch_op.add_column(sa.Column("signals", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("evidence", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("outcome", sa.String(length=40), nullable=True))
        batch_op.add_column(sa.Column("ats_family", sa.String(length=40), nullable=True))
        batch_op.add_column(sa.Column("host", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("history_key", sa.String(length=500), nullable=True))
        batch_op.add_column(
            sa.Column(
                "failure_class",
                sa.Enum(*_ALL_FAILURE_CLASSES, name="failure_class", create_type=False)
                if _is_pg()
                else sa.String(length=32),
                nullable=True,
            )
        )
        batch_op.add_column(sa.Column("stop_reason", sa.String(length=20), nullable=True))

    with op.batch_alter_table("run_verdicts", schema=None) as batch_op:
        batch_op.add_column(sa.Column("source", sa.String(length=20), nullable=True))

    with op.batch_alter_table("domain_skills", schema=None) as batch_op:
        batch_op.add_column(sa.Column("source_run_id", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("scope", sa.String(length=20), nullable=True))

    with op.batch_alter_table("user_settings", schema=None) as batch_op:
        batch_op.add_column(sa.Column("application_answers", sa.JSON(), nullable=True))
        batch_op.add_column(
            sa.Column(
                "live_apply_enabled",
                sa.Boolean(),
                server_default=sa.false(),
                nullable=False,
            )
        )

    for table in ("run_verdicts", "run_diagnoses"):
        _dedupe(table)
        _make_run_id_unique(table, unique=True)

    op.create_table(
        "site_accounts",
        sa.Column("scope", sa.String(length=255), nullable=False),
        sa.Column("login_email", sa.String(length=254), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("credential_kind", sa.String(length=32), nullable=False),
        sa.Column("credential_ref", sa.String(length=64), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=_NOW, nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=_NOW, nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "scope", name="uq_site_account_user_scope"),
    )
    op.create_index("ix_site_accounts_user_id", "site_accounts", ["user_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_site_accounts_user_id", table_name="site_accounts")
    op.drop_table("site_accounts")

    for table in ("run_diagnoses", "run_verdicts"):
        _make_run_id_unique(table, unique=False)

    # Rows holding a value the 0012 code cannot load are remapped first (the PostgreSQL enum
    # values themselves cannot be removed; SQLite has no constraint to change).
    new_classes = ", ".join(f"'{v}'" for v in _FAILURE_CLASSES_NEW)
    op.execute(
        sa.text(
            f"UPDATE run_diagnoses SET failure_class = 'unknown' WHERE failure_class IN ({new_classes})"
        )  # noqa: S608
    )
    # 'unconfirmed' means the form may already have been submitted: keep a marker so a 0012
    # retry does not silently double-submit to the employer.
    op.execute(
        sa.text(
            "UPDATE applications SET status = 'failed', notes = "
            "'Submitted but unconfirmed (0013 downgrade): check your email or the site before retrying' "
            "WHERE status = 'unconfirmed'"
        )
    )
    op.execute(sa.text("UPDATE domain_skills SET status = 'retired' WHERE status = 'candidate'"))

    with op.batch_alter_table("user_settings", schema=None) as batch_op:
        batch_op.drop_column("live_apply_enabled")
        batch_op.drop_column("application_answers")

    with op.batch_alter_table("domain_skills", schema=None) as batch_op:
        batch_op.drop_column("scope")
        batch_op.drop_column("source_run_id")

    with op.batch_alter_table("run_verdicts", schema=None) as batch_op:
        batch_op.drop_column("source")

    with op.batch_alter_table("run_trajectories", schema=None) as batch_op:
        for column in (
            "stop_reason",
            "failure_class",
            "history_key",
            "host",
            "ats_family",
            "outcome",
            "evidence",
            "signals",
        ):
            batch_op.drop_column(column)

    with op.batch_alter_table("applications", schema=None) as batch_op:
        batch_op.drop_column("submission_evidence")
        batch_op.drop_column("outcome")
        batch_op.drop_column("confirmation_id")
