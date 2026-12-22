"""Resume management service.

Handles upload, listing, generation, and scoring of resumes.
Uses DocumentParser for real file parsing and SkillMatcher for skill extraction.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import re
import uuid
import zipfile
from pathlib import Path
from typing import Any

import structlog
from fastapi import UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_settings
from app.core.doc_extract import strip_controls
from app.core.documents.generator import DocumentGenerator
from app.core.documents.parser import DocumentParser, ParsedResume
from app.core.documents.sandbox import ResumeParseError
from app.core.exceptions import AutoApplyError, RecordNotFoundError
from app.core.llm.factory import build_llm_client_for_user
from app.core.storage import StorageService, get_storage, keys
from app.core.storage.documents import (
    DOCX_CONTENT_TYPE,
    PDF_CONTENT_TYPE,
    persist_generated_document,
)
from app.models.job import Job
from app.models.resume import Resume
from app.models.user import User
from app.schemas.resume import (
    ResumeGenerateRequest,
    ResumeListResponse,
    ResumeResponse,
    ResumeScoreRequest,
    ResumeScoreResponse,
    ResumeUploadResponse,
)

logger = structlog.get_logger(__name__)

UPLOAD_DIR = Path("data/uploads")

_parser = DocumentParser()


def _extract_skills_text_based(text: str) -> list[str]:
    """Extract skills using the SkillMatcher text-based approach.

    Falls back gracefully if spaCy is not available by using only
    the regex-based word matching in SkillMatcher.extract_skills.
    """
    try:
        from app.core.ats.skill_matcher import SKILL_VARIATIONS

        lower = text.lower()
        import re

        found: list[str] = []
        seen: set[str] = set()
        for canonical, variations in SKILL_VARIATIONS.items():
            if canonical in seen:
                continue
            if re.search(rf"\b{re.escape(canonical)}\b", lower):
                found.append(canonical)
                seen.add(canonical)
                continue
            for variant in variations:
                if re.search(rf"\b{re.escape(variant)}\b", lower):
                    found.append(canonical)
                    seen.add(canonical)
                    break
        return found
    except Exception:
        logger.warning("skill_extraction_fallback_failed")
        return []


def _extract_skills(text: str) -> list[str]:
    """Extract skills, trying spaCy-backed SkillMatcher first, then text-only."""
    try:
        from app.core.ats.nlp import get_nlp
        from app.core.ats.skill_matcher import SkillMatcher

        matcher = SkillMatcher(get_nlp())
        return sorted(matcher.extract_skills(text))
    except Exception:
        logger.info("spacy_unavailable_using_text_extraction")
        return _extract_skills_text_based(text)


class ResumeUploadError(AutoApplyError):
    """An upload rejected for a user-fixable reason; carries the HTTP status for the route."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message, code=code)
        self.status_code = status_code


_PARSE_FAILED_MESSAGE = "We could not read text from this file. Upload a text-based PDF or DOCX."
MAX_CONTENT_TEXT_CHARS = 100_000


def _has_valid_magic(content: bytes, file_ext: str) -> bool:
    """Check the file signature (never trust the client-supplied MIME type)."""
    if file_ext == ".pdf":
        return content.startswith(b"%PDF-")
    if file_ext == ".docx":
        if not content.startswith(b"PK\x03\x04"):
            return False
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                return "[Content_Types].xml" in zf.namelist()
        except zipfile.BadZipFile:
            return False
    return False


async def _lock_user_for_cap(db: AsyncSession, user_id: str) -> None:
    """Serialize resume-cap check + insert per user (PostgreSQL row lock; SQLite is serial).

    The lock is held until the surrounding transaction commits/rolls back, so concurrent
    uploads for one user queue here instead of all passing the count check.
    """
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        return
    # FOR NO KEY UPDATE still serializes uploads but does not conflict with the FOR KEY
    # SHARE lock FK inserts (refresh_tokens, applications, ...) take on the users row.
    await db.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))


async def _enforce_resume_cap(db: AsyncSession, user_id: str, max_resumes: int) -> None:
    base_count = (
        await db.execute(
            select(func.count())
            .select_from(Resume)
            .where(Resume.user_id == user_id, Resume.type == "base")
        )
    ).scalar_one()
    if base_count >= max_resumes:
        raise ResumeUploadError(
            409,
            "RESUME_LIMIT",
            f"Resume limit reached ({max_resumes}). Delete one to upload another.",
        )


async def upload_resume(
    db: AsyncSession,
    file: UploadFile,
    user_id: str,
) -> ResumeUploadResponse:
    """Validate, parse, and store a resume file.

    Rejects (nothing is saved) when the file is oversize (413), has the wrong signature
    (415), the user is at their resume cap (409), or no text can be extracted (422).

    Raises:
        ResumeUploadError: With the HTTP status/code for the failure.
    """
    limits = get_settings().limits
    file_ext = Path(file.filename or "resume.pdf").suffix.lower()

    content = await file.read(limits.max_upload_bytes + 1)
    if len(content) > limits.max_upload_bytes:
        raise ResumeUploadError(
            413,
            "FILE_TOO_LARGE",
            f"File too large. Max {limits.max_upload_bytes // (1024 * 1024)}MB.",
        )
    if not _has_valid_magic(content, file_ext):
        raise ResumeUploadError(
            415, "UNSUPPORTED_FILE", "This file does not look like a valid PDF or DOCX."
        )

    # Fast unlocked pre-check; the authoritative locked re-check happens before insert.
    await _enforce_resume_cap(db, user_id, limits.max_resumes_per_user)

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    file_id = uuid.uuid4().hex
    dest = UPLOAD_DIR / f"{file_id}{file_ext}"
    dest.write_bytes(content)

    try:
        try:
            parsed: ParsedResume = await _parser.parse(dest)
        except ResumeParseError as exc:
            logger.warning("resume_parse_rejected", file=file.filename, reason=exc.message)
            raise ResumeUploadError(422, "RESUME_PARSE_FAILED", exc.message) from exc
        except Exception as exc:
            logger.warning("resume_parse_failed", file=file.filename, error=str(exc))
            raise ResumeUploadError(422, "RESUME_PARSE_FAILED", _PARSE_FAILED_MESSAGE) from exc
        parsed_text = parsed.raw_text
        if not parsed_text.strip():
            logger.warning("resume_parse_empty", file=file.filename)
            raise ResumeUploadError(422, "RESUME_PARSE_FAILED", _PARSE_FAILED_MESSAGE)
        word_count = parsed.word_count
        skills_detected = _extract_skills(parsed_text)
        logger.info(
            "resume_parsed_successfully",
            file=file.filename,
            word_count=word_count,
            skills_count=len(skills_detected),
        )

        # Move the upload into per-tenant storage (the column holds the storage key).
        upload_key = keys.upload_key(user_id, file_id, file_ext.lstrip("."))
        content_type = PDF_CONTENT_TYPE if file_ext == ".pdf" else DOCX_CONTENT_TYPE
        await StorageService(get_storage(), user_id).put(
            upload_key, content, content_type=content_type
        )
    finally:
        with contextlib.suppress(OSError):
            dest.unlink()

    # Lock only around re-count + insert so parsing/storage I/O never holds the row lock.
    try:
        await _lock_user_for_cap(db, user_id)
        await _enforce_resume_cap(db, user_id, limits.max_resumes_per_user)
    except ResumeUploadError:
        with contextlib.suppress(Exception):
            await StorageService(get_storage(), user_id).delete(upload_key)
        raise

    resume = Resume(
        user_id=user_id,
        name=file.filename or "Untitled Resume",
        type="base",
        template_id="modern",
        file_path_pdf=upload_key if file_ext == ".pdf" else None,
        file_path_docx=upload_key if file_ext == ".docx" else None,
        content_text=strip_controls(parsed_text)[:MAX_CONTENT_TEXT_CHARS],
        parse_status="ok",
        parse_error=None,
    )
    db.add(resume)
    try:
        await db.commit()
    except Exception:
        # Do not orphan the stored upload when the row cannot be inserted.
        await db.rollback()
        with contextlib.suppress(Exception):
            await StorageService(get_storage(), user_id).delete(upload_key)
        raise
    await db.refresh(resume)

    logger.info("resume_uploaded", resume_id=resume.id, filename=file.filename)

    return ResumeUploadResponse(
        id=resume.id,
        name=resume.name,
        file_format=file_ext.lstrip("."),
        word_count=word_count,
        skills_detected=skills_detected,
        parse_status="ok",
        parse_error=None,
    )


async def list_resumes(db: AsyncSession) -> ResumeListResponse:
    """List all resumes.

    Args:
        db: Async database session.

    Returns:
        List of all resumes with total count.
    """
    result = await db.execute(select(Resume).order_by(Resume.created_at.desc()))
    resumes = list(result.scalars().all())
    items = [ResumeResponse.model_validate(r) for r in resumes]
    return ResumeListResponse(items=items, total=len(items))


async def get_resume(db: AsyncSession, resume_id: str) -> Resume:
    """Get a resume by ID or raise RecordNotFoundError."""
    result = await db.execute(select(Resume).where(Resume.id == resume_id))
    resume = result.scalar_one_or_none()
    if resume is None:
        raise RecordNotFoundError("Resume", resume_id)
    return resume


async def delete_resume(db: AsyncSession, resume_id: str, user_id: str) -> None:
    """Delete a resume by ID and remove its files from storage.

    Args:
        db: Async database session.
        resume_id: UUID of the resume to delete.
        user_id: Owner user ID for tenant storage isolation.

    Raises:
        RecordNotFoundError: If resume does not exist.
    """
    resume = await get_resume(db, resume_id)
    storage = StorageService(get_storage(), user_id)
    for path in (resume.file_path_pdf, resume.file_path_docx):
        if path:
            try:
                await storage.delete(path)
            except Exception as exc:
                logger.warning("resume_file_delete_failed", path=path, error=str(exc))
    await db.delete(resume)
    await db.commit()
    logger.info("resume_deleted", resume_id=resume_id, user_id=user_id)


async def _get_job(db: AsyncSession, job_id: str) -> Job:
    """Get a job by ID or raise RecordNotFoundError."""
    result = await db.execute(select(Job).where(Job.id == job_id))
    job = result.scalar_one_or_none()
    if job is None:
        raise RecordNotFoundError("Job", job_id)
    return job


def _build_resume_data_from_text(content_text: str) -> dict[str, Any]:
    """Convert raw resume text into structured data for templates.

    Extracts contact info, sections, and skills from plain text using
    the same regex patterns as DocumentParser.
    """
    from app.core.documents.parser import (
        _EMAIL_RE,
        _GITHUB_RE,
        _LINKEDIN_RE,
        _PHONE_RE,
        _SECTION_HEADERS,
    )

    lines = content_text.split("\n")
    name = lines[0].strip() if lines else ""

    # Extract contact info
    email_m = _EMAIL_RE.search(content_text)
    phone_m = _PHONE_RE.search(content_text)
    linkedin_m = _LINKEDIN_RE.search(content_text)
    github_m = _GITHUB_RE.search(content_text)

    # Extract sections by header
    sections: dict[str, str] = {}
    current_section = ""
    current_content: list[str] = []
    lower_headers = {h.lower() for h in _SECTION_HEADERS}

    for line in lines[1:]:
        stripped = line.strip()
        if stripped.lower().rstrip(":") in lower_headers:
            if current_section:
                sections[current_section] = "\n".join(current_content).strip()
            current_section = stripped.lower().rstrip(":")
            current_content = []
        elif current_section:
            current_content.append(stripped)

    if current_section:
        sections[current_section] = "\n".join(current_content).strip()

    # Build skills list
    skills_text = sections.get("skills", "") or sections.get("technical skills", "")
    skills = [s.strip() for s in re.split(r"[,\n•·|]", skills_text) if s.strip()]

    # Build experience entries
    exp_text = (
        sections.get("experience", "")
        or sections.get("work experience", "")
        or sections.get("professional experience", "")
    )
    experience = _parse_experience_section(exp_text) if exp_text else []

    # Build education entries
    edu_text = sections.get("education", "") or sections.get("academic background", "")
    education = _parse_education_section(edu_text) if edu_text else []

    # Certifications
    cert_text = sections.get("certifications", "") or sections.get("certificates", "")
    certifications = [c.strip() for c in cert_text.split("\n") if c.strip()] if cert_text else []

    summary = (
        sections.get("summary", "")
        or sections.get("professional summary", "")
        or sections.get("objective", "")
        or sections.get("profile", "")
    )

    return {
        "name": name,
        "email": email_m.group() if email_m else "",
        "phone": phone_m.group() if phone_m else "",
        "location": "",
        "linkedin": linkedin_m.group() if linkedin_m else "",
        "github": github_m.group() if github_m else "",
        "title": "",
        "summary": summary,
        "skills": skills,
        "experience": experience,
        "education": education,
        "certifications": certifications,
        "projects": [],
    }


def _parse_experience_section(text: str) -> list[dict[str, Any]]:
    """Parse experience section text into structured entries."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        # Heuristic: lines that look like titles (short, no bullet)
        if not stripped.startswith(("•", "-", "*", "·")) and len(stripped) < 80:
            if current:
                entries.append(current)
            current = {
                "title": stripped,
                "company": "",
                "duration": "",
                "description": "",
            }
        elif current:
            current["description"] += stripped.lstrip("•-*· ") + "\n"

    if current:
        entries.append(current)
    return entries


def _parse_education_section(text: str) -> list[dict[str, Any]]:
    """Parse education section text into structured entries."""
    entries: list[dict[str, Any]] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith(("•", "-", "*")):
            continue
        entries.append(
            {
                "degree": stripped,
                "institution": "",
                "year": "",
            }
        )
    return entries


async def generate_tailored_resume(
    db: AsyncSession,
    request: ResumeGenerateRequest,
    user_id: str,
) -> ResumeResponse:
    """Generate a tailored resume for a specific job using LLM.

    Loads the base resume and target job, tailors the content via LLM,
    renders to PDF/DOCX, and stores the result.

    Args:
        db: Async database session.
        request: Generation parameters (base_resume_id, job_id, template, formats).

    Returns:
        The generated tailored resume response.
    """
    base = await get_resume(db, request.base_resume_id)
    job = await _get_job(db, request.job_id)

    # Build structured data from base resume text
    resume_data = _build_resume_data_from_text(base.content_text or "")

    # Generate via DocumentGenerator (LLM tailoring + rendering)
    llm = await build_llm_client_for_user(db, user_id)
    generator = DocumentGenerator(llm_client=llm)
    doc = await generator.generate_resume(
        resume_data=resume_data,
        job_description=job.description or "",
        template_name=request.template_id,
        formats=request.output_formats,
    )

    # Move rendered files into per-tenant storage; columns hold the storage keys.
    pdf_key, docx_key = await persist_generated_document(user_id, doc)

    # Create the tailored resume record
    tailored = Resume(
        user_id=user_id,
        name=f"Tailored - {base.name}",
        type="tailored",
        template_id=request.template_id,
        base_resume_id=request.base_resume_id,
        job_id=request.job_id,
        file_path_pdf=pdf_key,
        file_path_docx=docx_key,
        content_text=base.content_text,
    )
    db.add(tailored)
    await db.commit()
    await db.refresh(tailored)

    logger.info(
        "tailored_resume_generated",
        resume_id=tailored.id,
        base_id=request.base_resume_id,
        job_id=request.job_id,
        has_pdf=doc.pdf_path is not None,
        has_docx=doc.docx_path is not None,
    )
    return ResumeResponse.model_validate(tailored)


async def score_resume(
    db: AsyncSession,
    resume_id: str,
    request: ResumeScoreRequest,
) -> ResumeScoreResponse:
    """Score a resume against a job listing using multi-factor ATS analysis.

    Loads the resume text and job description from the database, then
    uses ResumeScorer for real scoring. Falls back to a basic keyword
    overlap score if spaCy is not available.

    Args:
        db: Async database session.
        resume_id: UUID of the resume.
        request: Scoring request with target job ID.

    Returns:
        Detailed ATS score breakdown.
    """
    resume = await get_resume(db, resume_id)
    job = await _get_job(db, request.job_id)

    resume_text = resume.content_text or ""
    job_description = job.description or ""

    if not resume_text.strip():
        logger.warning("score_resume_empty_text", resume_id=resume_id)
        return ResumeScoreResponse(
            resume_id=resume_id,
            job_id=request.job_id,
            overall_score=0.0,
            skill_score=0.0,
            experience_score=0.0,
            education_score=0.0,
            keyword_score=0.0,
            missing_skills=["Resume has no parsed text content"],
            suggestions=["Re-upload your resume to enable parsing"],
        )

    try:
        # Offload the synchronous, CPU-bound spaCy scoring to a thread so it never blocks the
        # event loop (the cached model in core.ats.nlp keeps the load cost one-time).
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            _score_with_full_engine,
            resume_id,
            request.job_id,
            resume_text,
            job,
        )
    except Exception as exc:
        logger.warning(
            "full_scoring_failed_using_fallback",
            error=str(exc),
        )
        return _score_with_text_fallback(
            resume_id,
            request.job_id,
            resume_text,
            job_description,
        )


def _score_with_full_engine(
    resume_id: str,
    job_id: str,
    resume_text: str,
    job: Job,
) -> ResumeScoreResponse:
    """Score with the shared ATS engine (cached spaCy pipeline + extracted profile)."""
    from app.core.ats.engine import score_resume_against_job

    details = score_resume_against_job(resume_text, job)
    return ResumeScoreResponse(
        resume_id=resume_id,
        job_id=job_id,
        overall_score=details.overall_score,
        skill_score=details.skill_score,
        experience_score=details.experience_score,
        education_score=details.education_score,
        keyword_score=details.keyword_score,
        missing_skills=details.missing_required_skills,
        suggestions=details.improvement_suggestions,
    )


def _score_with_text_fallback(
    resume_id: str,
    job_id: str,
    resume_text: str,
    job_description: str,
) -> ResumeScoreResponse:
    """Basic keyword overlap scoring when spaCy is unavailable."""
    resume_skills = set(_extract_skills(resume_text))
    job_skills = set(_extract_skills(job_description))

    if job_skills:
        matched = resume_skills & job_skills
        skill_score = len(matched) / len(job_skills)
        missing = sorted(job_skills - resume_skills)
    else:
        skill_score = 0.5
        missing = []

    # Simple keyword overlap
    resume_words = set(resume_text.lower().split())
    job_words = set(job_description.lower().split()) - {
        "the",
        "a",
        "an",
        "is",
        "are",
        "and",
        "or",
        "to",
        "in",
        "of",
        "for",
        "with",
        "on",
        "at",
        "by",
        "from",
        "as",
        "we",
        "you",
        "your",
        "our",
    }
    keyword_score = len(resume_words & job_words) / len(job_words) if job_words else 0.0

    overall = 0.5 * skill_score + 0.5 * min(keyword_score, 1.0)

    suggestions: list[str] = []
    if missing:
        suggestions.append(f"Add these skills to your resume: {', '.join(missing[:5])}")
    if keyword_score < 0.4:
        suggestions.append("Mirror more terminology from the job description in your resume.")

    return ResumeScoreResponse(
        resume_id=resume_id,
        job_id=job_id,
        overall_score=round(overall, 4),
        skill_score=round(skill_score, 4),
        experience_score=0.0,
        education_score=0.0,
        keyword_score=round(min(keyword_score, 1.0), 4),
        missing_skills=missing,
        suggestions=suggestions,
    )


async def optimize_resume(
    db: AsyncSession,
    resume_id: str,
    user_id: str,
    job_id: str | None = None,
) -> ResumeResponse:
    """Optimize a resume for ATS compatibility using LLM rewriting.

    Scores the resume, gets improvement suggestions, then uses the LLM
    to rewrite the content for maximum ATS pass-through. Creates a new
    optimized resume record linked to the original.

    Args:
        db: Async database session.
        resume_id: ID of the resume to optimize.
        job_id: Target job ID. Falls back to resume.job_id if absent.

    Returns:
        The newly created optimized resume.
    """
    resume = await get_resume(db, resume_id)
    target_job_id = job_id or resume.job_id
    if not target_job_id:
        raise RecordNotFoundError("Job", "none (no job_id provided)")

    job = await _get_job(db, target_job_id)
    resume_text = resume.content_text or ""
    job_description = job.description or ""

    # Score the resume to get detailed breakdown
    score_result = await score_resume(
        db,
        resume_id,
        ResumeScoreRequest(job_id=target_job_id),
    )
    # Persist the pre-optimization score on the SOURCE resume so the optimized
    # copy's base (via base_resume_id) durably carries the "before" score; the
    # commit below flushes this session-attached instance.
    resume.ats_score = score_result.overall_score

    # Get optimizer suggestions
    score_breakdown = {
        "overall_score": score_result.overall_score,
        "skill_score": score_result.skill_score,
        "experience_score": score_result.experience_score,
        "education_score": score_result.education_score,
        "keyword_score": score_result.keyword_score,
        "missing_skills": score_result.missing_skills,
    }

    try:
        from app.core.ats.nlp import get_nlp
        from app.core.ats.optimizer import ATSOptimizer
        from app.core.ats.skill_matcher import SkillMatcher

        optimizer = ATSOptimizer(skill_matcher=SkillMatcher(get_nlp()))
        from app.core.ats.scorer import ScoreDetails

        # Build a minimal ScoreDetails for the optimizer
        details = ScoreDetails(
            overall_score=score_result.overall_score,
            skill_score=score_result.skill_score,
            experience_score=score_result.experience_score,
            education_score=score_result.education_score,
            keyword_score=score_result.keyword_score,
            missing_required_skills=score_result.missing_skills,
            improvement_suggestions=score_result.suggestions,
        )
        suggestions = optimizer.suggest_improvements(
            details,
            resume_text,
            job_description,
        )
    except Exception:
        logger.warning("ats_optimizer_unavailable", exc_info=True)
        suggestions = score_result.suggestions

    # Use LLM to rewrite the resume
    from app.core.llm.prompts.ats_optimize import (
        ATS_OPTIMIZE_SYSTEM_PROMPT,
        render_ats_optimize_prompt,
    )
    from app.core.llm.prompts.resume_tailor import TailoredResumeData

    llm = await build_llm_client_for_user(db, user_id)
    prompt = render_ats_optimize_prompt(
        resume_text,
        job_description,
        score_breakdown,
        suggestions,
    )
    optimized_data = await llm.complete_with_structured_output(
        prompt=prompt,
        output_schema=TailoredResumeData,
        system_prompt=ATS_OPTIMIZE_SYSTEM_PROMPT,
        purpose="ats_optimize",
    )

    # Render optimized resume to PDF/DOCX
    generator = DocumentGenerator(llm_client=None)
    doc = await generator.generate_resume(
        resume_data=optimized_data.model_dump(),
        job_description="",
        template_name=resume.template_id,
        formats=["pdf", "docx"],
    )

    pdf_key, docx_key = await persist_generated_document(user_id, doc)

    # Create new optimized resume record
    optimized = Resume(
        user_id=user_id,
        name=f"Optimized - {resume.name}",
        type="optimized",
        template_id=resume.template_id,
        base_resume_id=resume_id,
        job_id=target_job_id,
        file_path_pdf=pdf_key,
        file_path_docx=docx_key,
        content_text=resume_text,
    )
    db.add(optimized)
    await db.commit()
    await db.refresh(optimized)

    # Re-score the optimized resume
    try:
        new_score = await score_resume(
            db,
            optimized.id,
            ResumeScoreRequest(job_id=target_job_id),
        )
        optimized.ats_score = new_score.overall_score
        await db.commit()
        await db.refresh(optimized)
    except Exception:
        logger.warning("ats_rescore_failed", exc_info=True)

    logger.info(
        "resume_optimized",
        original_id=resume_id,
        optimized_id=optimized.id,
        original_score=score_result.overall_score,
        new_score=optimized.ats_score,
    )
    return ResumeResponse.model_validate(optimized)
