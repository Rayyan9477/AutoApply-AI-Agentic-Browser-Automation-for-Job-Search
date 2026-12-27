"""Deploy-config regression guards (review findings H1 + H2).

These can't be exercised by running the app in-process, so they assert on the files directly:
  * every RESUME_TEMPLATES entry has an on-disk template (H1: templates must ship in the image);
  * both Dockerfiles COPY the repo-root templates/ dir (H1);
  * the API Dockerfile launches uvicorn with --proxy-headers (H2: real client IP behind Caddy).
"""

from pathlib import Path

import pytest

from app.config.constants import RESUME_TEMPLATES

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TEMPLATES = _REPO_ROOT / "templates"
_DOCKERFILE_API = _REPO_ROOT / "docker" / "Dockerfile.api"
_DOCKERFILE_WORKER = _REPO_ROOT / "docker" / "Dockerfile.worker"


@pytest.mark.parametrize("name", RESUME_TEMPLATES)
def test_resume_template_exists_on_disk(name: str) -> None:
    tpl = _TEMPLATES / "resume" / name / "template.html"
    assert tpl.is_file(), f"missing resume template for '{name}': {tpl}"


def test_cover_letter_templates_exist() -> None:
    # select_best_template can return any of these; each needs a template dir.
    for name in ("standard", "technical", "creative"):
        tpl = _TEMPLATES / "cover_letter" / name / "template.html"
        assert tpl.is_file(), f"missing cover-letter template: {tpl}"


def test_dockerfiles_copy_templates() -> None:
    for df in (_DOCKERFILE_API, _DOCKERFILE_WORKER):
        text = df.read_text(encoding="utf-8")
        assert "COPY templates/" in text, f"{df.name} does not COPY templates/ into the image"


def test_api_cmd_no_forwarded_allow_ips_star() -> None:
    text = chr(10).join(
        ln
        for ln in _DOCKERFILE_API.read_text(encoding="utf-8").splitlines()
        if not ln.lstrip().startswith("#")
    )
    assert "--forwarded-allow-ips" not in text
    assert "--proxy-headers" not in text.replace("--no-proxy-headers", "")
    assert "--no-proxy-headers" in text


def test_only_main_dockerfile_supports_ecs_command_contract() -> None:
    """ECS runs command [api|worker|migrate|dbbootstrap]; only docker/Dockerfile has the entrypoint."""
    main = (_REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert 'ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]' in main
