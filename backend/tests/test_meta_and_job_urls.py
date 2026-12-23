"""SURF-5: public /meta/features contract and http(s)-only job URLs."""

from app.config.settings import get_settings
from app.core.automation.platforms.base import JobListing
from app.schemas.job import JobListingResponse
from app.services.job_persist import _listing_to_job


async def test_features_matches_settings(anon_client):
    r = await anon_client.get("/api/v1/meta/features")
    assert r.status_code == 200
    assert "max-age=60" in r.headers["cache-control"]
    s = get_settings()
    body = r.json()
    assert body == {
        "registration_mode": str(getattr(s.registration_mode, "value", s.registration_mode)),
        "live_apply": s.browser.live_apply,
        "board_search": s.features.board_search,
        "session_import": s.features.session_import,
        "byo_llm_keys": False,
        "support_email": s.support_email,
        "terms_version": s.legal.terms_version,
        "max_upload_mb": s.limits.max_upload_bytes // (1024 * 1024),
        "captcha_site_key": s.captcha.site_key,
        "email_verification_required": s.auth.require_email_verification,
    }


async def test_features_reflect_captcha_and_verification(anon_client, monkeypatch):
    from pydantic import SecretStr

    s = get_settings()
    monkeypatch.setattr(s.captcha, "site_key", "0x4AAAA-test")
    monkeypatch.setattr(s.captcha, "secret_key", SecretStr("supersecretvalue"))
    monkeypatch.setattr(s.auth, "require_email_verification", True)
    r = await anon_client.get("/api/v1/meta/features")
    body = r.json()
    assert body["captcha_site_key"] == "0x4AAAA-test"
    assert body["email_verification_required"] is True
    assert "supersecretvalue" not in r.text


async def test_features_has_no_secrets(anon_client):
    text = (await anon_client.get("/api/v1/meta/features")).text.lower()
    for word in ("key", "secret", "password", "token", "database"):
        assert word not in text.replace("byo_llm_keys", "").replace("captcha_site_key", "")


def test_javascript_url_dropped():
    job = _listing_to_job(
        JobListing(
            platform="p", platform_job_id="1", title="t", company="c", url="javascript:alert(1)"
        ),
        "u1",
    )
    assert job.url in ("", None)
    for bad in ("data:text/html,x", "file:///etc/passwd", "ftp://x.com/a"):
        assert _listing_to_job(
            JobListing(platform="p", platform_job_id="1", title="t", company="c", url=bad), "u1"
        ).url in ("", None)


def test_https_url_kept():
    job = _listing_to_job(
        JobListing(
            platform="p", platform_job_id="1", title="t", company="c", url="https://x.com/j/1"
        ),
        "u1",
    )
    assert job.url == "https://x.com/j/1"


def test_response_refuses_non_http():
    from datetime import datetime

    base = dict(
        id="1",
        platform="p",
        platform_job_id="1",
        title="t",
        company="c",
        location="",
        description="",
        status="new",
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    assert JobListingResponse(url="javascript:x", **base).url is None
    assert JobListingResponse(url="http://a.com", **base).url == "http://a.com"


async def test_features_support_email_is_root_setting(anon_client, monkeypatch):
    monkeypatch.setattr(get_settings(), "support_email", "support@autoapply.example")
    body = (await anon_client.get("/api/v1/meta/features")).json()
    assert body["support_email"] == "support@autoapply.example"
