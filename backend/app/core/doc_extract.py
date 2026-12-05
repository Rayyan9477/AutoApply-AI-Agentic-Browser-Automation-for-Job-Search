"""Hostile-input-safe text extraction for PDF/DOCX, importable in a bare child process.

This module is deliberately light (stdlib + ``app.core.exceptions`` only; the heavy parsing
libraries are imported inside the functions) so a ``spawn``-ed sandbox child starts fast
instead of importing the whole ``app.core.documents`` package (WeasyPrint, LiteLLM, ...).

Every message raised here is USER-SAFE (no paths, no stack traces). The parent logs the
internal reason separately.
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass
from typing import Any

from app.core.exceptions import ParseError

GENERIC_FAILURE = "We could not read this file. Please upload a valid, unprotected PDF or DOCX."
# A member must exceed this before the ratio rule applies: tiny XML parts legitimately hit
# high ratios, and they cannot hurt us (the total-size cap still bounds everything).
RATIO_MIN_MEMBER_BYTES = 64 * 1024
MAX_COMPRESSION_RATIO = 100
_ARCHIVE_SUFFIXES = (".zip", ".7z", ".rar", ".gz", ".tgz", ".tar", ".bz2", ".xz", ".jar")
_CHUNK = 64 * 1024
# Child address-space cap (POSIX only). Sized so MAX_CONCURRENCY children plus the API
# process fit the 1 GiB Fargate task; lxml needs ~11x the XML size, hence the XML cap.
CHILD_MEMORY_LIMIT_BYTES = 512 * 1024**2
MAX_XML_MEMBER_BYTES = 10 * 1024 * 1024  # any single XML part (word/document.xml, ...)
MAX_TEXT_CHARS = 200_000  # extracted text is capped in the child, before the pipe


@dataclass(frozen=True)
class Limits:
    """Parser limits, passed explicitly so the child never reads settings."""

    max_pages: int
    max_uncompressed_bytes: int
    max_zip_members: int
    max_child_memory_bytes: int = CHILD_MEMORY_LIMIT_BYTES


def _rejected(message: str) -> ParseError:
    return ParseError("", message)


def precheck_docx(path: str, limits: Limits) -> None:
    """Reject zip bombs before python-docx touches the file.

    Checks member count, declared sizes, compression ratio, nested archives, and then streams
    every member counting REAL decompressed bytes (the declared size is attacker-controlled).
    """
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise _rejected(GENERIC_FAILURE) from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > limits.max_zip_members:
            raise _rejected("This document has too many internal parts to process.")
        declared = 0
        for info in infos:
            if info.filename.lower().endswith(_ARCHIVE_SUFFIXES):
                raise _rejected("Documents containing embedded archives are not accepted.")
            declared += info.file_size
            if info.file_size > MAX_XML_MEMBER_BYTES and info.filename.lower().endswith(
                (".xml", ".rels")
            ):
                raise _rejected("This document is too large once unpacked.")
            if (
                info.file_size >= RATIO_MIN_MEMBER_BYTES
                and info.file_size > MAX_COMPRESSION_RATIO * max(info.compress_size, 1)
            ):
                raise _rejected("This document is not accepted (suspicious compression).")
        if declared > limits.max_uncompressed_bytes:
            raise _rejected("This document is too large once unpacked.")
        actual = 0
        for info in infos:
            member_actual = 0
            is_xml = info.filename.lower().endswith((".xml", ".rels"))
            with zf.open(info) as member:
                while chunk := member.read(_CHUNK):
                    actual += len(chunk)
                    member_actual += len(chunk)
                    if actual > limits.max_uncompressed_bytes or (
                        is_xml and member_actual > MAX_XML_MEMBER_BYTES
                    ):
                        raise _rejected("This document is too large once unpacked.")


_CTRL_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def strip_controls(text: str) -> str:
    """Drop C0 control chars (keeps \\t \\n \\r). PostgreSQL rejects U+0000 in text columns."""
    return _CTRL_RE.sub("", text)


def extract_pdf_text(path: str, max_pages: int) -> str:
    """Extract PDF text; the page cap is checked before any extraction."""
    from pypdf import PdfReader

    reader = PdfReader(path)
    if len(reader.pages) > max_pages:
        raise _rejected(f"This PDF has too many pages (max {max_pages}).")
    pages: list[str] = []
    total = 0
    for page in reader.pages:
        text = strip_controls(page.extract_text() or "")
        if text.strip():
            pages.append(text)
            total += len(text)
            if total > MAX_TEXT_CHARS:
                break
    if not pages:
        raise _rejected("No text content found in PDF")
    return "\n".join(pages)[:MAX_TEXT_CHARS]


def extract_docx_text(path: str) -> str:
    """Extract DOCX paragraph text (call :func:`precheck_docx` first)."""
    from docx import Document

    doc = Document(path)
    paragraphs: list[str] = []
    total = 0
    for para in doc.paragraphs:
        text = strip_controls(para.text).strip()
        if text:
            paragraphs.append(text)
            total += len(text)
            if total > MAX_TEXT_CHARS:
                break
    if not paragraphs:
        raise _rejected("No text content found in DOCX")
    return "\n".join(paragraphs)[:MAX_TEXT_CHARS]


def extract_text(path: str, suffix: str, limits: Limits) -> str:
    """Run the checks and extraction for one file (child process or inline)."""
    if suffix == ".pdf":
        return extract_pdf_text(path, limits.max_pages)
    if suffix == ".docx":
        precheck_docx(path, limits)
        return extract_docx_text(path)
    raise _rejected(f"Unsupported format '{suffix}'")


def child_entry(
    conn: Any,
    target: Any,
    args: tuple[Any, ...],
    memory_limit: int = CHILD_MEMORY_LIMIT_BYTES,
) -> None:
    """Sandbox child: cap memory (POSIX), run ``target``, report ``(kind, payload)``.

    ``("ok", result)``, ``("rejected", safe_message)`` or ``("error", internal_reason)``.
    """
    try:
        try:
            import resource  # POSIX only

            resource.setrlimit(  # type: ignore[attr-defined,unused-ignore]
                resource.RLIMIT_AS,  # type: ignore[attr-defined,unused-ignore]
                (memory_limit,) * 2,
            )
        except (ImportError, ValueError, OSError):
            pass
        try:
            result = target(*args)
        except ParseError as exc:
            conn.send(("rejected", exc.message))
        except MemoryError:
            conn.send(("error", "MemoryError (address-space limit)"))
        except Exception as exc:
            conn.send(("error", f"{type(exc).__name__}: {str(exc)[:300]}"))
        else:
            conn.send(("ok", result))
    finally:
        conn.close()
