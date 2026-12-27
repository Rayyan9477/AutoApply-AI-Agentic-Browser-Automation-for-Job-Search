"""Static checks on the production image artifacts (no Docker daemon required)."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DOCKER = ROOT / "docker"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _instructions(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def test_prod_base_is_bookworm() -> None:
    assert re.search(r"^FROM python:3\.11-slim-bookworm\b", _read(DOCKER / "Dockerfile"), re.M)


def test_all_dockerfiles_pin_bookworm() -> None:
    for name in ("Dockerfile", "Dockerfile.api", "Dockerfile.worker", "Dockerfile.backend"):
        text = _read(DOCKER / name)
        froms = re.findall(r"^FROM (\S+)", text, re.M)
        assert froms and all("bookworm" in f for f in froms), name


def test_prod_has_no_browser() -> None:
    code = _instructions(_read(DOCKER / "Dockerfile")).lower()
    assert "playwright install" not in code
    assert "chromium" not in code


def test_non_root_user() -> None:
    text = _read(DOCKER / "Dockerfile")
    users = re.findall(r"^USER (\S+)", text, re.M)
    assert users and users[-1] not in ("root", "0")


def test_alembic_ini_and_runtime_dirs_copied() -> None:
    text = _read(DOCKER / "Dockerfile")
    for src in ("backend/alembic.ini", "backend/app/", "backend/scripts/", "templates/"):
        assert re.search(rf"^COPY {re.escape(src)}\s", text, re.M), src


def test_telemetry_vars_present() -> None:
    text = _read(DOCKER / "Dockerfile")
    assert "ANONYMIZED_TELEMETRY=false" in text
    assert "BROWSER_USE_CLOUD_SYNC=false" in text


def test_rds_ca_bundle_downloaded() -> None:
    text = _read(DOCKER / "Dockerfile")
    assert "https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem" in text
    assert "/etc/ssl/rds/global-bundle.pem" in text


def test_healthcheck_livez() -> None:
    text = _read(DOCKER / "Dockerfile")
    assert re.search(r"^HEALTHCHECK", text, re.M)
    assert "/livez" in text


def test_entrypoint_commands_present() -> None:
    ep = _read(DOCKER / "entrypoint.sh")
    assert "uvicorn app.main:app --host 0.0.0.0 --port 8000" in ep
    assert "arq app.workers.tasks.WorkerSettings" in ep
    assert "python -m scripts.migrate" in ep
    assert "python -m scripts.dbbootstrap" in ep
    assert 'ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]' in _read(DOCKER / "Dockerfile")


def test_no_proxy_headers_in_prod_image() -> None:
    for name in ("Dockerfile", "Dockerfile.api", "entrypoint.sh"):
        assert "--proxy-headers" not in _instructions(_read(DOCKER / name)), name


def test_entrypoint_is_lf_only() -> None:
    assert b"\r" not in (DOCKER / "entrypoint.sh").read_bytes()


def test_dockerignore_excludes_secrets_and_junk() -> None:
    lines = {ln.strip() for ln in _read(ROOT / ".dockerignore").splitlines()}
    for pat in (".env*", "node_modules", ".pytest_cache", "data/", "infra/cdk.out"):
        assert pat in lines or f"**/{pat}" in lines, pat


def test_entrypoint_api_disables_uvicorn_proxy_header_trust() -> None:
    text = _read(DOCKER / "entrypoint.sh")
    api_line = next(ln for ln in text.splitlines() if ln.strip().startswith("api)"))
    assert "uvicorn app.main:app" in api_line
    assert "--no-proxy-headers" in api_line
    # The header comment must say so too (it previously claimed uvicorn simply had no trust flags).
    assert "--no-proxy-headers" in chr(10).join(
        ln for ln in text.splitlines() if ln.startswith("#")
    )


# --- constraints.txt: every Python install must honour the tested pin set ---------------------------
_ALL_DOCKERFILES = ("Dockerfile", "Dockerfile.api", "Dockerfile.worker", "Dockerfile.backend")


def _logical_lines(text: str) -> list[str]:
    """Dockerfile instructions with comments dropped and `\\` continuations joined."""
    return _instructions(text).replace("\\\r\n", " ").replace("\\\n", " ").splitlines()


_PIP_INSTALL = re.compile(r"\bpip3?\s+install\b")
_CONSTRAINED = re.compile(r"(?:^|\s)(?:-c|--constraint)(?:\s+|=)constraints\.txt(?=\s|$)")
_SHELL_SEP = re.compile(r"&&|\|\||[;|]")  # one RUN may chain several commands


def _pip_installs(text: str) -> list[str]:
    """Every shell command of every RUN that runs ``pip install`` (each chained one on its own)."""
    return [
        re.sub(r"^RUN\s+", "", cmd.strip())
        for ln in _logical_lines(text)
        for cmd in _SHELL_SEP.split(ln)
        if _PIP_INSTALL.search(cmd)
    ]


def _unconstrained(text: str) -> list[str]:
    """The ``pip install`` commands of ``text`` that do not pass ``constraints.txt``."""
    return [cmd for cmd in _pip_installs(text) if not _CONSTRAINED.search(cmd)]


@pytest.mark.parametrize(
    ("run", "bad"),
    [
        ("RUN pip install -c constraints.txt .", []),
        ("RUN pip install --constraint constraints.txt .", []),
        ("RUN pip install --constraint=constraints.txt .", []),  # valid pip spelling
        ("RUN pip install --no-cache-dir . \\\n    -c constraints.txt", []),  # continuation
        ("RUN pip install .", ["pip install ."]),
        ("RUN pip3 install .", ["pip3 install ."]),
        ("RUN python -m pip install x", ["python -m pip install x"]),
        ("RUN uv pip install --system x", ["uv pip install --system x"]),
        ("RUN pip install -c constraint.txt .", ["pip install -c constraint.txt ."]),
        ("RUN pip install -c constraints.txt.bak .", ["pip install -c constraints.txt.bak ."]),
        # a second, unconstrained install chained into a constrained RUN
        (
            "RUN pip install -c constraints.txt . \\\n    && pip install -U fastapi",
            ["pip install -U fastapi"],
        ),
        ("RUN pip install -c constraints.txt . ; pip install x", ["pip install x"]),
        ("RUN pip install -c constraints.txt . || pip install x", ["pip install x"]),
        ("RUN pip install x | tee log && pip install -c constraints.txt .", ["pip install x"]),
    ],
)
def test_constraints_guard_checks_every_pip_command(run: str, bad: list[str]) -> None:
    assert _unconstrained(run) == bad


def test_every_pip_install_uses_constraints_file() -> None:
    for name in _ALL_DOCKERFILES:
        text = _read(DOCKER / name)
        assert _pip_installs(text), name
        assert _unconstrained(text) == [], name


def test_constraints_file_is_copied_before_install() -> None:
    for name in _ALL_DOCKERFILES:
        text = _instructions(_read(DOCKER / name))
        copy = re.search(r"^COPY\b[^\n]*\bbackend/constraints\.txt\b[^\n]*\s\./?\s*$", text, re.M)
        install = re.search(r"\bpip install\b", text)
        assert copy and install and copy.start() < install.start(), name


def test_constraints_file_exists_and_not_dockerignored() -> None:
    assert (ROOT / "backend" / "constraints.txt").is_file()
    ignore = [
        ln.strip()
        for ln in _read(ROOT / ".dockerignore").splitlines()
        if ln.strip() and not ln.startswith("#")
    ]
    assert not any(
        re.fullmatch(r"(\*\*/)?(backend/)?(constraints\.txt|\*\.txt|backend)/?", p) for p in ignore
    )
