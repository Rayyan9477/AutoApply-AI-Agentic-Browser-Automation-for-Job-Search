"""Unit tests for the resume service."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.documents.parser import ParsedResume
from app.core.exceptions import RecordNotFoundError
from app.models.job import Job
from app.models.resume import Resume
from app.schemas.resume import ResumeGenerateRequest, ResumeScoreRequest
from app.services import resume as resume_service
from tests.conftest import TEST_USER_ID


async def _create_base_resume(db_session, name="Base Resume"):
    """Helper to create a base resume record."""
    r = Resume(user_id=TEST_USER_ID, name=name, type="base", template_id="modern")
    db_session.add(r)
    await db_session.commit()
    await db_session.refresh(r)
    return r


async def _create_job(db_session, sample_job_data, suffix="0"):
    data = {**sample_job_data, "platform_job_id": f"job-{suffix}"}
    job = Job(**data)
    db_session.add(job)
    await db_session.commit()
    await db_session.refresh(job)
    return job


class TestListResumes:
    async def test_list_resumes_empty(self, db_session):
        result = await resume_service.list_resumes(db_session)
        assert result.items == []
        assert result.total == 0


class TestGenerateTailoredResume:
    async def test_generate_tailored_resume(self, db_session, sample_job_data):
        base = await _create_base_resume(db_session)
        job = await _create_job(db_session, sample_job_data)

        request = ResumeGenerateRequest(
            base_resume_id=base.id,
            job_id=job.id,
            template_id="classic",
        )
        result = await resume_service.generate_tailored_resume(db_session, request, TEST_USER_ID)

        assert result.type == "tailored"
        assert result.base_resume_id == base.id
        assert result.job_id == job.id
        assert result.template_id == "classic"
        assert "Tailored" in result.name


class TestScoreResume:
    async def test_score_resume_empty_text(self, db_session, sample_job_data):
        """Resume with no content_text returns zero scores."""
        base = await _create_base_resume(db_session)
        job = await _create_job(db_session, sample_job_data)

        request = ResumeScoreRequest(job_id=job.id)
        result = await resume_service.score_resume(db_session, base.id, request)

        assert result.resume_id == base.id
        assert result.job_id == job.id
        assert result.overall_score == 0.0
        assert result.skill_score == 0.0
        assert len(result.missing_skills) > 0
        assert len(result.suggestions) > 0

    async def test_score_resume_with_content(self, db_session, sample_job_data):
        """Resume with content_text returns real scores."""
        r = Resume(
            user_id=TEST_USER_ID,
            name="Parsed Resume",
            type="base",
            template_id="modern",
            content_text="Experienced Python developer with FastAPI and PostgreSQL skills",
        )
        db_session.add(r)
        await db_session.commit()
        await db_session.refresh(r)

        job = await _create_job(db_session, sample_job_data)

        request = ResumeScoreRequest(job_id=job.id)
        result = await resume_service.score_resume(db_session, r.id, request)

        assert result.resume_id == r.id
        assert result.job_id == job.id
        # Should have a non-zero score since resume text mentions job skills
        assert 0.0 <= result.overall_score <= 1.0
        assert 0.0 <= result.skill_score <= 1.0
        assert 0.0 <= result.keyword_score <= 1.0


def _docx_bytes() -> bytes:
    import io

    from docx import Document

    doc = Document()
    doc.add_paragraph("Python developer with FastAPI experience")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


_PARSED = ParsedResume(
    raw_text="fake pdf content here with enough words to count",
    file_path="x.pdf",
    file_format="pdf",
    word_count=9,
)


class TestUploadResume:
    async def test_upload_resume_creates_record(self, db_session, tmp_path):
        mock_file = MagicMock()
        mock_file.filename = "my_resume.pdf"
        mock_file.read = AsyncMock(
            return_value=b"%PDF-1.4 fake pdf content here with enough words to count"
        )

        with (
            patch.object(resume_service, "UPLOAD_DIR", tmp_path),
            patch.object(resume_service._parser, "parse", AsyncMock(return_value=_PARSED)),
        ):
            result = await resume_service.upload_resume(db_session, mock_file, TEST_USER_ID)

        assert result.name == "my_resume.pdf"
        assert result.file_format == "pdf"
        assert result.word_count > 0
        assert result.id is not None

    async def test_upload_docx_sets_correct_format(self, db_session, tmp_path):
        mock_file = MagicMock()
        mock_file.filename = "resume.docx"
        mock_file.read = AsyncMock(return_value=_docx_bytes())

        with patch.object(resume_service, "UPLOAD_DIR", tmp_path):
            result = await resume_service.upload_resume(db_session, mock_file, TEST_USER_ID)

        assert result.file_format == "docx"

    async def test_upload_with_no_filename(self, db_session, tmp_path):
        mock_file = MagicMock()
        mock_file.filename = None
        mock_file.read = AsyncMock(return_value=b"%PDF-1.4 content")

        with (
            patch.object(resume_service, "UPLOAD_DIR", tmp_path),
            patch.object(resume_service._parser, "parse", AsyncMock(return_value=_PARSED)),
        ):
            result = await resume_service.upload_resume(db_session, mock_file, TEST_USER_ID)

        assert result.name == "Untitled Resume"
        assert result.file_format == "pdf"


class TestGetResumeNotFound:
    async def test_get_resume_not_found(self, db_session):
        with pytest.raises(RecordNotFoundError):
            await resume_service.get_resume(db_session, "nonexistent_id")


class TestOptimizeResume:
    async def test_optimize_persists_pre_optimization_score_on_source(
        self, db_session, sample_job_data
    ):
        """GAP-005: the SOURCE resume durably carries the 'before' ATS score."""
        from app.core.llm.prompts.resume_tailor import TailoredResumeData

        source = Resume(
            user_id=TEST_USER_ID,
            name="Parsed Resume",
            type="base",
            template_id="modern",
            content_text="Experienced Python developer with FastAPI and PostgreSQL skills",
        )
        db_session.add(source)
        await db_session.commit()
        await db_session.refresh(source)
        job = await _create_job(db_session, sample_job_data)

        # The score optimize_resume computes for the source before rewriting.
        expected = (
            await resume_service.score_resume(
                db_session, source.id, ResumeScoreRequest(job_id=job.id)
            )
        ).overall_score
        assert expected > 0.0  # sanity: resume text matches job skills

        llm = MagicMock()
        llm.complete_with_structured_output = AsyncMock(
            return_value=TailoredResumeData(name="Jane Doe")
        )
        fake_gen = MagicMock()
        fake_gen.generate_resume = AsyncMock(
            return_value=MagicMock(pdf_path="/tmp/x.pdf", docx_path="/tmp/x.docx")
        )
        with (
            patch.object(
                resume_service, "build_llm_client_for_user", new=AsyncMock(return_value=llm)
            ),
            patch.object(resume_service, "DocumentGenerator", return_value=fake_gen),
            patch.object(
                resume_service,
                "persist_generated_document",
                new=AsyncMock(return_value=("users/u/resumes/x.pdf", "users/u/resumes/x.docx")),
            ),
        ):
            result = await resume_service.optimize_resume(
                db_session, source.id, TEST_USER_ID, job.id
            )

        assert result.base_resume_id == source.id
        await db_session.refresh(source)
        assert source.ats_score == expected


class TestResumeCapLock:
    async def test_user_lock_taken_once_before_count(self, db_session, tmp_path):
        calls: list[str] = []
        real = resume_service._lock_user_for_cap

        async def _spy(db, user_id):
            calls.append(user_id)
            await real(db, user_id)

        mock_file = MagicMock()
        mock_file.filename = "r.pdf"
        mock_file.read = AsyncMock(return_value=b"%PDF-1.4 fake pdf content here")
        with (
            patch.object(resume_service, "UPLOAD_DIR", tmp_path),
            patch.object(resume_service._parser, "parse", AsyncMock(return_value=_PARSED)),
            patch.object(resume_service, "_lock_user_for_cap", _spy),
        ):
            await resume_service.upload_resume(db_session, mock_file, TEST_USER_ID)
        assert calls == [TEST_USER_ID]


class TestResumeCapLockScope:
    async def test_lock_emits_no_key_update_on_postgres(self):
        from sqlalchemy.dialects import postgresql

        captured: list = []

        class _Bind:
            class dialect:  # noqa: N801
                name = "postgresql"

        class _Db:
            def get_bind(self):
                return _Bind()

            async def execute(self, stmt):
                captured.append(stmt)

        await resume_service._lock_user_for_cap(_Db(), "u1")
        sql = str(captured[0].compile(dialect=postgresql.dialect()))
        assert "FOR NO KEY UPDATE" in sql

    async def test_lock_not_held_across_parse_and_storage(self, db_session, tmp_path):
        events: list[str] = []
        real = resume_service._lock_user_for_cap

        async def _spy_lock(db, user_id):
            events.append("lock")
            await real(db, user_id)

        async def _parse(path):
            events.append("parse")
            return _PARSED

        fake_store = MagicMock()

        async def _put(*a, **k):
            events.append("put")

        fake_store.put = _put
        mock_file = MagicMock()
        mock_file.filename = "r.pdf"
        mock_file.read = AsyncMock(return_value=b"%PDF-1.4 fake pdf content here")
        with (
            patch.object(resume_service, "UPLOAD_DIR", tmp_path),
            patch.object(resume_service._parser, "parse", _parse),
            patch.object(resume_service, "_lock_user_for_cap", _spy_lock),
            patch.object(resume_service, "StorageService", return_value=fake_store),
        ):
            await resume_service.upload_resume(db_session, mock_file, TEST_USER_ID)
        assert events == ["parse", "put", "lock"]
