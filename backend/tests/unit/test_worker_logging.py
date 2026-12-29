"""Worker startup configures structlog/stdlib logging like the API lifespan does."""

from __future__ import annotations

import logging

import pytest
import structlog

from app.workers import tasks


@pytest.fixture
def restore_logging():
    """Hermetic: start from an empty root and restore root, arq and structlog state after."""
    root = logging.getLogger()
    arq_logger = logging.getLogger("arq")
    saved_root = (list(root.handlers), root.level)
    saved_arq = (list(arq_logger.handlers), arq_logger.propagate, arq_logger.level)
    saved_structlog = dict(structlog.get_config())
    root.handlers.clear()  # pytest's capture handlers must not leak into the assertions
    yield
    root.handlers[:] = saved_root[0]
    root.setLevel(saved_root[1])
    arq_logger.handlers[:] = saved_arq[0]
    arq_logger.propagate = saved_arq[1]
    arq_logger.setLevel(saved_arq[2])
    structlog.reset_defaults()
    structlog.configure(**saved_structlog)


async def test_on_startup_configures_logging_before_sentry(monkeypatch, restore_logging):
    calls: list[tuple] = []
    import app.observability.logging as obs_logging
    import app.observability.sentry as obs_sentry

    monkeypatch.setattr(obs_logging, "configure_logging", lambda *a: calls.append(("log", *a)))
    monkeypatch.setattr(obs_sentry, "init_sentry", lambda c: calls.append(("sentry", c)) or False)

    await tasks._on_startup({})

    settings = tasks.get_settings()
    assert calls[0] == ("log", settings.log_level, settings.environment.value)
    assert calls[1] == ("sentry", "worker")


async def test_on_startup_installs_structlog_formatter(monkeypatch, restore_logging):
    import app.observability.sentry as obs_sentry

    monkeypatch.setattr(obs_sentry, "init_sentry", lambda c: False)
    await tasks._on_startup({})

    root = logging.getLogger()
    assert any(isinstance(h.formatter, structlog.stdlib.ProcessorFormatter) for h in root.handlers)


async def test_on_startup_stops_arq_propagating_to_root(monkeypatch, restore_logging):
    """A4: arq keeps its own handler, so it must not also propagate to the new root handler."""
    import app.observability.sentry as obs_sentry

    monkeypatch.setattr(obs_sentry, "init_sentry", lambda c: False)
    arq_logger = logging.getLogger("arq")
    arq_logger.propagate = True  # independent of whatever an earlier test left behind

    await tasks._on_startup({})

    assert arq_logger.propagate is False


async def test_arq_records_not_duplicated_through_root(monkeypatch, restore_logging):
    import logging.config

    from arq.logs import default_log_config

    import app.observability.sentry as obs_sentry

    monkeypatch.setattr(obs_sentry, "init_sentry", lambda c: False)
    arq_logger = logging.getLogger("arq")
    saved = (list(arq_logger.handlers), arq_logger.propagate)
    try:
        logging.config.dictConfig(default_log_config(False))
        await tasks._on_startup({})

        seen: list[logging.Handler] = []
        lg: logging.Logger | None = logging.getLogger("arq.worker")
        while lg is not None:
            seen.extend(lg.handlers)
            if not lg.propagate:
                break
            lg = lg.parent
        assert len(seen) == 1
    finally:
        arq_logger.handlers[:] = saved[0]
        arq_logger.propagate = saved[1]


def test_on_startup_does_not_import_app_main_and_tags_worker():
    """Importing app.main builds the API (init_sentry('api')), making the worker's init a no-op."""
    import subprocess
    import sys
    import textwrap

    code = textwrap.dedent(
        """
        import asyncio, sys
        import app.db.schema_check as sc
        import app.observability.sentry as obs

        async def _ok(engine):
            return None

        sc.assert_schema_at_head = _ok
        seen = []
        real = obs.init_sentry
        obs.init_sentry = lambda c: seen.append(c) or real(c)
        from app.workers import tasks
        asyncio.run(tasks._on_startup({}))
        assert seen == ["worker"], seen
        assert "app.main" not in sys.modules
        print("OK")
        """
    )
    import os

    env = {**os.environ, "SENTRY_DSN": "https://k@example.invalid/1", "ENVIRONMENT": "development"}
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OK" in proc.stdout
