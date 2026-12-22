"""Resume database model."""

from typing import TYPE_CHECKING

from sqlalchemy import Float, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TenantMixin, TimestampMixin, UUIDPrimaryKeyMixin, pg_enum
from app.models.enums import ResumeType

if TYPE_CHECKING:
    from app.models.application import Application


class Resume(UUIDPrimaryKeyMixin, TimestampMixin, TenantMixin, Base):
    """A resume document (base or tailored)."""

    __tablename__ = "resumes"
    __table_args__ = (Index("ix_resume_type", "type"),)

    # Identity
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    type: Mapped[ResumeType] = mapped_column(
        pg_enum(ResumeType, "resume_type"), nullable=False, default=ResumeType.BASE
    )

    # Lineage (tailored resumes link to their base)
    base_resume_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("resumes.id", ondelete="SET NULL"),
        nullable=True,
    )
    job_id: Mapped[str | None] = mapped_column(
        String(32),
        ForeignKey("jobs.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Template used
    template_id: Mapped[str] = mapped_column(String(50), nullable=False, default="modern")

    # File paths
    file_path_pdf: Mapped[str | None] = mapped_column(String(500), nullable=True)
    file_path_docx: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # Scoring
    ats_score: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Extracted text for search and analysis
    content_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Parse outcome: ok | failed | pending
    parse_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ok", server_default="ok"
    )
    parse_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Relationships
    base_resume: Mapped["Resume | None"] = relationship(
        remote_side="Resume.id",
        backref="tailored_versions",
    )
    applications: Mapped[list["Application"]] = relationship(
        back_populates="resume",
    )

    def __repr__(self) -> str:
        return f"<Resume(id={self.id}, name='{self.name}', type='{self.type}')>"
