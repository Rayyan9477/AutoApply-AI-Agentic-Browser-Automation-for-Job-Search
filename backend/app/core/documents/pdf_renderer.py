"""PDF document renderer using WeasyPrint.

Renders Jinja2 HTML templates to PDF files. All blocking I/O from
WeasyPrint and Jinja2 is offloaded to a thread-pool executor so the
async event loop is never blocked.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import structlog

from app.core.exceptions import GenerationError, TemplateError

logger = structlog.get_logger(__name__)


def make_safe_url_fetcher(allowed_roots: tuple[Path, ...]) -> Callable[..., dict[str, Any]]:
    """WeasyPrint url_fetcher allowing only ``data:`` URIs and files under ``allowed_roots``.

    Everything else (http, https, ftp, other file paths) raises ``ValueError`` so user-controlled
    HTML cannot make the server fetch internal endpoints (e.g. the Fargate task-role credentials).
    """
    roots = tuple(r.resolve() for r in allowed_roots)

    def fetcher(url: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        from urllib.parse import unquote, urlparse
        from urllib.request import url2pathname

        from weasyprint import default_url_fetcher  # type: ignore[import-untyped]

        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        if scheme == "data":
            return default_url_fetcher(url, *args, **kwargs)  # type: ignore[no-any-return]
        if scheme == "file" and parsed.netloc in ("", "localhost"):
            path = Path(url2pathname(unquote(parsed.path))).resolve()
            if any(path == r or r in path.parents for r in roots):
                return default_url_fetcher(url, *args, **kwargs)  # type: ignore[no-any-return]
        raise ValueError(f"Blocked url fetch: scheme '{scheme}' not allowed")

    return fetcher


class PDFRenderer:
    """Renders Jinja2 HTML templates to PDF via WeasyPrint.

    Args:
        templates_dir: Root directory containing template subdirectories.
            Expected layout: ``templates_dir/resume/<name>/template.html``.
    """

    def __init__(self, templates_dir: Path = Path("templates")) -> None:
        self._templates_dir = templates_dir

    async def render(
        self,
        template_name: str,
        context: dict[str, Any],
        output_path: Path,
    ) -> Path:
        """Render an HTML template to PDF.

        Args:
            template_name: Template directory name (e.g. ``"modern"``).
            context: Template variables (name, experience, skills, etc.).
            output_path: Where to save the generated PDF.

        Returns:
            The ``output_path`` on success.

        Raises:
            TemplateError: If the template directory or files are missing.
            GenerationError: If WeasyPrint rendering fails.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            self._render_sync,
            template_name,
            context,
            output_path,
        )

    async def render_html_string(
        self,
        html_content: str,
        output_path: Path,
        css_string: str | None = None,
    ) -> Path:
        """Render a raw HTML string to PDF.

        Args:
            html_content: Complete HTML document string.
            output_path: Where to save the generated PDF.
            css_string: Optional CSS to apply to the document.

        Returns:
            The ``output_path`` on success.

        Raises:
            GenerationError: If WeasyPrint rendering fails.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            self._render_html_sync,
            html_content,
            output_path,
            css_string,
        )

    def _render_sync(
        self,
        template_name: str,
        context: dict[str, Any],
        output_path: Path,
    ) -> Path:
        """Synchronous rendering pipeline: Jinja2 -> HTML -> WeasyPrint -> PDF."""
        from jinja2 import Environment, FileSystemLoader, select_autoescape
        from weasyprint import CSS, HTML

        template_dir = self._templates_dir / "resume" / template_name
        if not template_dir.exists():
            raise TemplateError(
                template_name,
                f"Template directory not found at {template_dir}",
            )

        html_file = template_dir / "template.html"
        if not html_file.exists():
            raise TemplateError(
                template_name,
                f"template.html not found in {template_dir}",
            )

        # autoescape on: resume fields are user text; without it, values containing <, >, & are
        # parsed as HTML by WeasyPrint and silently dropped. All resume templates interpolate
        # plain text (no |safe), so escaping is correct.
        env = Environment(
            loader=FileSystemLoader(str(template_dir)),
            autoescape=select_autoescape(["html", "xml"]),
        )
        template = env.get_template("template.html")
        html_content = template.render(**context)

        # Load template CSS if present
        css_path = template_dir / "style.css"
        stylesheets: list[CSS] = []
        if css_path.exists():
            stylesheets.append(CSS(filename=str(css_path)))

        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            HTML(
                string=html_content,
                base_url=str(template_dir),
                url_fetcher=make_safe_url_fetcher((self._templates_dir,)),
            ).write_pdf(str(output_path), stylesheets=stylesheets)
        except Exception as exc:
            raise GenerationError(
                f"PDF rendering failed for template '{template_name}': {exc}",
            ) from exc

        logger.info(
            "pdf_rendered",
            template=template_name,
            output=str(output_path),
            size_bytes=output_path.stat().st_size,
        )
        return output_path

    def _render_html_sync(
        self,
        html_content: str,
        output_path: Path,
        css_string: str | None,
    ) -> Path:
        """Render raw HTML string to PDF."""
        from weasyprint import CSS, HTML  # (untyped module already ignored in _render_sync)

        stylesheets: list[CSS] = []
        if css_string:
            stylesheets.append(CSS(string=css_string))

        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            HTML(
                string=html_content,
                url_fetcher=make_safe_url_fetcher((self._templates_dir,)),
            ).write_pdf(str(output_path), stylesheets=stylesheets)
        except Exception as exc:
            raise GenerationError(
                f"PDF rendering from HTML string failed: {exc}",
            ) from exc

        logger.info(
            "pdf_rendered_from_html",
            output=str(output_path),
            size_bytes=output_path.stat().st_size,
        )
        return output_path
