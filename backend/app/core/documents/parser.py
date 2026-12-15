"""Resume and document parser supporting PDF and DOCX formats."""

import asyncio
import re
from pathlib import Path

import structlog
from pydantic import BaseModel, ConfigDict, Field

from app.config.settings import get_settings
from app.core import doc_extract
from app.core.documents.sandbox import ResumeParseError, extract_isolated
from app.core.exceptions import ParseError

logger = structlog.get_logger(__name__)

_SECTION_HEADERS: list[str] = [
    "summary",
    "objective",
    "professional summary",
    "profile",
    "experience",
    "work experience",
    "professional experience",
    "employment",
    "education",
    "academic background",
    "skills",
    "technical skills",
    "core competencies",
    "competencies",
    "certifications",
    "certificates",
    "licenses",
    "projects",
    "personal projects",
    "key projects",
    "publications",
    "awards",
    "honors",
    "volunteer",
    "volunteering",
    "community involvement",
    "languages",
    "interests",
    "references",
]
# Public, immutable view of the recognised headers (lowercase, no trailing colon).
SECTION_HEADERS: frozenset[str] = frozenset(_SECTION_HEADERS)

_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_PHONE_RE = re.compile(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}")
_LINKEDIN_RE = re.compile(r"(?:https?://)?(?:www\.)?linkedin\.com/in/[a-zA-Z0-9_-]+")
_GITHUB_RE = re.compile(r"(?:https?://)?(?:www\.)?github\.com/[a-zA-Z0-9_-]+")


def extract_sections(text: str) -> dict[str, str]:
    """Split resume text into sections by matching known header lines.

    A header is a line whose lowercased text (minus a trailing colon) is one of
    ``_SECTION_HEADERS``. Text before the first header is not part of any section.

    Args:
        text: Full resume text.

    Returns:
        Mapping of normalized section name to its (stripped) content.
    """
    sections: dict[str, str] = {}
    current_section: str | None = None
    current_lines: list[str] = []

    for line in text.split("\n"):
        stripped = line.strip()
        normalized = stripped.lower().rstrip(":")

        if normalized in _SECTION_HEADERS:
            if current_section is not None:
                sections[current_section] = "\n".join(current_lines).strip()
            current_section = normalized
            current_lines = []
        elif current_section is not None:
            current_lines.append(stripped)

    if current_section is not None:
        sections[current_section] = "\n".join(current_lines).strip()

    return sections


class ParsedResume(BaseModel):
    """Structured data extracted from a parsed resume."""

    model_config = ConfigDict(frozen=True)

    raw_text: str
    file_path: str
    file_format: str
    sections: dict[str, str] = Field(default_factory=dict)
    contact_info: dict[str, str] = Field(default_factory=dict)
    skills: list[str] = Field(default_factory=list)
    word_count: int = 0


class DocumentParser:
    """Async parser for PDF and DOCX resume files.

    Delegates blocking I/O to a thread-pool executor so the event
    loop is never blocked by file reads or library calls.
    """

    _SUPPORTED_FORMATS: frozenset[str] = frozenset({".pdf", ".docx"})

    async def parse(self, file_path: Path) -> ParsedResume:
        """Parse a resume file and extract structured data.

        Args:
            file_path: Path to the PDF or DOCX file.

        Returns:
            ``ParsedResume`` with extracted text and metadata.

        Raises:
            ParseError: If the file cannot be read or parsed.
        """
        path = Path(file_path)
        if not path.exists():
            raise ParseError(str(path), "File does not exist")

        suffix = path.suffix.lower()
        if suffix not in self._SUPPORTED_FORMATS:
            raise ParseError(
                str(path),
                f"Unsupported format '{suffix}'. Supported: {', '.join(self._SUPPORTED_FORMATS)}",
            )

        logger.info("parsing_document", file_path=str(path), format=suffix)
        try:
            if get_settings().parser.isolation == "process":
                raw_text = await extract_isolated(str(path), suffix)
            else:
                raw_text = await self._parse_inline(path, suffix)
        except ResumeParseError:
            raise
        except ParseError as exc:
            # Messages built with a file path are internal (logged); sandbox rejections
            # carry no path and are already user-safe.
            logger.info("document_parse_rejected", format=suffix, reason=exc.message)
            if exc.message.startswith("Failed to parse '"):
                raise ResumeParseError() from exc
            raise ResumeParseError(exc.message) from exc
        except Exception as exc:
            logger.warning("document_parse_failed", format=suffix, reason=str(exc)[:300])
            raise ResumeParseError() from exc

        sections = self._extract_sections(raw_text)
        contact_info = self._extract_contact_info(raw_text)
        skills = self._extract_skills_from_text(raw_text, sections)

        result = ParsedResume(
            raw_text=raw_text,
            file_path=str(path),
            file_format=suffix.lstrip("."),
            sections=sections,
            contact_info=contact_info,
            skills=skills,
            word_count=len(raw_text.split()),
        )
        logger.info(
            "document_parsed",
            file_path=str(path),
            word_count=result.word_count,
            sections_found=len(sections),
            skills_found=len(skills),
        )
        return result

    async def _parse_inline(self, path: Path, suffix: str) -> str:
        """In-process parse (``PARSER__ISOLATION=inline``) with the same pre-checks."""
        if suffix == ".pdf":
            return await asyncio.to_thread(self._parse_pdf_sync, path)
        limits = get_settings().parser
        await asyncio.to_thread(
            doc_extract.precheck_docx,
            str(path),
            doc_extract.Limits(
                limits.max_pages, limits.max_uncompressed_bytes, limits.max_zip_members
            ),
        )
        return await asyncio.to_thread(self._parse_docx_sync, path)

    def _parse_pdf_sync(self, file_path: Path) -> str:
        """Synchronous PDF parsing with pypdf (page cap enforced before extraction)."""
        try:
            return doc_extract.extract_pdf_text(str(file_path), get_settings().parser.max_pages)
        except ParseError:
            raise
        except ImportError as exc:
            raise ParseError(str(file_path), "pypdf is required for PDF parsing") from exc
        except Exception as exc:
            raise ParseError(str(file_path), f"Failed to read PDF: {exc}") from exc

    def _parse_docx_sync(self, file_path: Path) -> str:
        """Synchronous DOCX parsing with python-docx (see ``precheck_docx`` for bomb checks)."""
        try:
            return doc_extract.extract_docx_text(str(file_path))
        except ParseError:
            raise
        except ImportError as exc:
            raise ParseError(str(file_path), "python-docx is required for DOCX parsing") from exc

    def _extract_sections(self, text: str) -> dict[str, str]:
        """Extract resume sections (delegates to module-level :func:`extract_sections`)."""
        return extract_sections(text)

    def _extract_contact_info(self, text: str) -> dict[str, str]:
        """Extract email, phone, LinkedIn, and GitHub URLs from text.

        Args:
            text: Full resume text.

        Returns:
            Mapping of contact type to extracted value.
        """
        info: dict[str, str] = {}

        email_match = _EMAIL_RE.search(text)
        if email_match:
            info["email"] = email_match.group()

        phone_match = _PHONE_RE.search(text)
        if phone_match:
            info["phone"] = phone_match.group()

        linkedin_match = _LINKEDIN_RE.search(text)
        if linkedin_match:
            info["linkedin"] = linkedin_match.group()

        github_match = _GITHUB_RE.search(text)
        if github_match:
            info["github"] = github_match.group()

        return info

    def _extract_skills_from_text(self, text: str, sections: dict[str, str]) -> list[str]:
        """Extract skill keywords from resume text.

        Prioritizes the skills section if found; otherwise scans
        the full text for common skill patterns.

        Args:
            text: Full resume text.
            sections: Already-extracted sections dict.

        Returns:
            Deduplicated list of skill strings.
        """
        skills_text = ""
        for key in ("skills", "technical skills", "core competencies", "competencies"):
            if key in sections:
                skills_text = sections[key]
                break

        if not skills_text:
            skills_text = text

        raw_skills: list[str] = []
        for line in skills_text.split("\n"):
            line = line.strip()
            if not line:
                continue
            # Skills often listed with commas, pipes, bullets, or semicolons
            for delimiter in [",", "|", ";", "\u2022", "\u2023", "\u25e6"]:
                if delimiter in line:
                    raw_skills.extend(s.strip() for s in line.split(delimiter) if s.strip())
                    break
            else:
                # Single skill per line (common in bullet-point resumes)
                cleaned = line.lstrip("-*\u2022\u2023 ").strip()
                if cleaned and len(cleaned) < 60:
                    raw_skills.append(cleaned)

        # Deduplicate while preserving order
        seen: set[str] = set()
        unique: list[str] = []
        for skill in raw_skills:
            lower = skill.lower()
            if lower not in seen and len(skill) > 1:
                seen.add(lower)
                unique.append(skill)

        return unique
