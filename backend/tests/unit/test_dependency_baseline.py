"""browser-use 1.x dependency baseline (Lane A0): pins, forced companions and render smoke."""

import base64
import io
from importlib import metadata

import pytest


def _v(name: str) -> tuple[int, ...]:
    return tuple(int(p) for p in metadata.version(name).split(".")[:3] if p.isdigit())


def test_browser_use_is_the_pinned_1x_tag() -> None:
    assert metadata.version("browser-use") == "1.0.11"
    assert metadata.version("pydantic-ai-slim") == "2.66.0"


def test_security_floors() -> None:
    assert _v("pillow") >= (13, 0, 0)  # 62 advisories against 12.3.0
    assert (1, 10, 0) <= _v("starlette") < (2,)  # 2026 starlette advisories (fixed in 1.3.1+)
    assert (0, 166, 0) <= _v("fastapi") < (0, 167, 0)  # GHSA-f56c-v883-vx8r; rate-limit private key
    assert _v("python-multipart") >= (0, 0, 31)
    assert _v("anyio") >= (4, 14, 2)  # GHSA-82r6 / GHSA-5p39
    assert _v("jinja2") >= (3, 1, 6)
    assert _v("sentry-sdk") >= (2, 63, 0)  # FastAPI>=0.137 router tree
    assert _v("litellm") >= (1, 80, 17)
    assert _v("openai") >= (3, 31, 0) and _v("openai") < (4,)


def test_aioboto3_is_gone_in_favour_of_aiobotocore() -> None:
    with pytest.raises(metadata.PackageNotFoundError):
        metadata.version("aioboto3")
    assert _v("aiobotocore") >= (3, 0, 0)


def test_weasyprint_renders_a_pdf_with_an_embedded_image_on_pillow_13() -> None:
    pil_image = pytest.importorskip("PIL.Image")
    weasyprint = pytest.importorskip("weasyprint")
    buf = io.BytesIO()
    pil_image.new("RGB", (40, 40), (200, 30, 30)).save(buf, "PNG")
    uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    pdf = weasyprint.HTML(string=f'<h1>Resume</h1><img src="{uri}">').write_pdf()
    assert pdf.startswith(b"%PDF") and len(pdf) > 500


def test_browser_use_archive_is_hash_pinned_in_pyproject() -> None:
    import re
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'"browser-use @ (https://[^"]+)"', text)
    assert match, "browser-use must be a direct URL reference"
    assert re.search(r"#sha256=[0-9a-f]{64}$", match.group(1))


@pytest.mark.parametrize("sentry_dsn", ["", "http://publickey@127.0.0.1:9/1"])
def test_importing_the_graph_does_not_load_pydantic_ai(sentry_dsn: str) -> None:
    """Also with SENTRY_DSN set: importing app.main runs init_sentry('api') (no event is sent,
    the DSN is a closed local port and nothing is captured)."""
    import os
    import subprocess
    import sys

    code = (
        "import sys; import app.workers.tasks, app.main;"
        "from app.observability.sentry import init_sentry; init_sentry('worker');"
        "print([m for m in ('pydantic_ai', 'browser_use', 'mcp', 'google.genai')"
        " if m in sys.modules])"
    )
    env = {**os.environ, "SENTRY_DSN": sentry_dsn}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
    assert out.stdout.strip().splitlines()[-1] == "[]", out.stderr[-800:]


def test_no_app_code_runs_anyio_subprocesses() -> None:
    """GHSA-g36m-r6gw-cj73 (anyio >=4.5,<=4.16, no fix released): ``run_process`` /
    ``open_process`` with a single PathLike command runs it through a shell. The app never calls
    either; keep it that way until anyio ships a fix (re-check the advisory, then drop this)."""
    import re
    from pathlib import Path

    app = Path(__file__).resolve().parents[2] / "app"
    pattern = re.compile(r"\b(run_process|open_process)\b")
    hits = [
        str(p.relative_to(app))
        for p in app.rglob("*.py")
        if pattern.search(p.read_text(encoding="utf-8"))
    ]
    assert hits == []
