"""Unit tests verifying that queue-depth reads use ZCARD for Arq's sorted-set queue.

Task 6: Arq 0.28 stores ``arq:queue`` as a sorted set, so ``llen`` raises WRONGTYPE.
All queue-depth reads (dispatch, worker tasks, anomaly detection) must use ``zcard``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest
from arq.connections import ArqRedis

from app.config.settings import get_settings
from app.core.harness.anomaly import QUEUE_DEPTH_THRESHOLD, detect_anomalies
from app.observability.metrics import queue_depth
from app.services import dispatch


@pytest.mark.asyncio
async def test_detect_anomalies_finds_queue_depth_issue_on_sorted_set(db_session):
    """Detect anomalies yields a queue_depth issue when sorted set exceeds threshold."""
    fake = fakeredis.aioredis.FakeRedis()
    await fake.zadd("arq:queue", {f"j{i}": i for i in range(QUEUE_DEPTH_THRESHOLD + 1)})

    issues = await detect_anomalies(db_session, redis=fake)

    queue_issues = [issue for issue in issues if issue.category == "queue_depth"]
    assert len(queue_issues) == 1
    issue = queue_issues[0]
    assert issue.severity == "warning"
    assert issue.signals["depth"] == QUEUE_DEPTH_THRESHOLD + 1
    assert f"Queue backlog: {QUEUE_DEPTH_THRESHOLD + 1}" in issue.diagnosis


@pytest.mark.asyncio
async def test_metrics_refreshes_both_queue_depths_from_zcard(monkeypatch):
    """The API process (the only one scraped) publishes both arq backlogs on /metrics."""
    import httpx

    from app.main import app

    fake = fakeredis.aioredis.FakeRedis()
    bq = get_settings().browser.queue_name
    await fake.zadd("arq:queue", {"a": 1, "b": 2, "c": 3})
    await fake.zadd(bq, {"x": 1})
    monkeypatch.setattr("app.db.arq.get_arq_pool", lambda: fake)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.get("/metrics")
    assert resp.status_code == 200
    assert queue_depth.labels(queue_name="arq:queue")._value.get() == 3
    assert queue_depth.labels(queue_name=bq)._value.get() == 1


@pytest.mark.asyncio
async def test_metrics_survives_a_failing_redis(monkeypatch):
    import httpx

    from app.main import app

    pool = MagicMock()
    pool.zcard = AsyncMock(side_effect=RuntimeError("redis down"))
    monkeypatch.setattr("app.db.arq.get_arq_pool", lambda: pool)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.get("/metrics")
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_metrics_is_bounded_when_redis_hangs(monkeypatch):
    import asyncio

    import httpx

    from app.main import app

    async def never(*a, **k):
        await asyncio.sleep(3600)

    pool = MagicMock()
    pool.zcard = never
    monkeypatch.setattr("app.db.arq.get_arq_pool", lambda: pool)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        async with asyncio.timeout(4):
            resp = await c.get("/metrics")
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_metrics_invalidates_stale_depth_when_redis_fails(monkeypatch):
    import math

    import httpx

    from app.main import app

    bq = get_settings().browser.queue_name
    queue_depth.labels(queue_name="arq:queue").set(7)
    queue_depth.labels(queue_name=bq).set(5)
    pool = MagicMock()
    pool.zcard = AsyncMock(side_effect=RuntimeError("redis down"))
    monkeypatch.setattr("app.db.arq.get_arq_pool", lambda: pool)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.get("/metrics")
    assert resp.status_code == 200
    assert math.isnan(queue_depth.labels(queue_name="arq:queue")._value.get())
    assert math.isnan(queue_depth.labels(queue_name=bq)._value.get())


@pytest.mark.asyncio
async def test_enqueue_apply_updates_queue_depth_gauge():
    """dispatch.enqueue_apply sets the queue_depth gauge using zcard."""
    fake = fakeredis.aioredis.FakeRedis()
    pool = ArqRedis(connection_pool=fake.connection_pool)

    gauge = queue_depth.labels(queue_name=get_settings().browser.queue_name)
    gauge.set(0)

    job_id = await dispatch.enqueue_apply(pool, "test-app-id")

    assert job_id == "apply:test-app-id"
    assert gauge._value.get() == 1


@pytest.mark.asyncio
async def test_enqueue_apply_with_zcard_mock():
    """dispatch.enqueue_apply reads depth from zcard on pool mock."""
    pool = MagicMock()
    job = MagicMock()
    job.job_id = "apply:app-zcard"
    pool.enqueue_job = AsyncMock(return_value=job)
    pool.zcard = AsyncMock(return_value=42)

    gauge = dispatch.queue_depth.labels(queue_name=get_settings().browser.queue_name)
    gauge.set(0)

    job_id = await dispatch.enqueue_apply(pool, "app-zcard")

    assert job_id == "apply:app-zcard"
    assert gauge._value.get() == 42
