"""BE-05: platform-wide monthly LLM ceiling (soft cap, fail-closed in production)."""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.settings import Environment, get_settings
from app.core.exceptions import LLMBudgetExceededError
from app.core.llm import budget
from app.core.llm.client import LLMClient
from app.models.enums import LLMPurpose
from app.models.llm_usage import LLMUsage
from tests.conftest import TEST_USER_ID, ensure_users

OTHER_USER = "otheruser000000000000000000000bb"


def _usage(user_id: str, cost: float, created_at: datetime) -> LLMUsage:
    return LLMUsage(
        user_id=user_id,
        provider="openai",
        model="gpt-4o",
        cost_usd=cost,
        purpose=LLMPurpose.GENERAL,
        created_at=created_at,
    )


@pytest.fixture
def platform_cap(monkeypatch):
    monkeypatch.setattr(get_settings().llm, "platform_monthly_budget_usd", 10.0)


def _broken_db() -> MagicMock:
    broken = MagicMock()
    broken.execute = AsyncMock(side_effect=RuntimeError("db down"))
    return broken


class TestPlatformBudget:
    async def test_cap_sums_across_all_users(self, db_session, platform_cap):
        await ensure_users(db_session, TEST_USER_ID, OTHER_USER)
        now = datetime.utcnow()
        db_session.add_all([_usage(TEST_USER_ID, 6.0, now), _usage(OTHER_USER, 4.0, now)])
        await db_session.commit()
        with pytest.raises(LLMBudgetExceededError) as ei:
            await budget.assert_platform_within_budget(db_session)
        assert ei.value.code == "PLATFORM_BUDGET_EXCEEDED"
        assert ei.value.spent_usd == pytest.approx(10.0)
        assert ei.value.limit_usd == 10.0

    async def test_under_cap_passes_and_ignores_prior_months(self, db_session, platform_cap):
        await ensure_users(db_session, TEST_USER_ID, OTHER_USER)
        db_session.add_all(
            [
                _usage(TEST_USER_ID, 5.0, datetime.utcnow()),
                _usage(OTHER_USER, 4.0, datetime.utcnow()),
                _usage(OTHER_USER, 99.0, datetime(2020, 1, 15)),
            ]
        )
        await db_session.commit()
        await budget.assert_platform_within_budget(db_session)

    async def test_disabled_when_zero(self, db_session, monkeypatch):
        monkeypatch.setattr(get_settings().llm, "platform_monthly_budget_usd", 0.0)
        db_session.add(_usage(TEST_USER_ID, 999.0, datetime.utcnow()))
        await db_session.commit()
        await budget.assert_platform_within_budget(db_session)

    async def test_fails_closed_in_production(self, platform_cap, monkeypatch):
        monkeypatch.setattr(get_settings(), "environment", Environment.PRODUCTION)
        with pytest.raises(LLMBudgetExceededError) as ei:
            await budget.assert_platform_within_budget(_broken_db())
        assert ei.value.code == "BUDGET_CHECK_UNAVAILABLE"

    async def test_production_fail_open_flag_lets_through(self, platform_cap, monkeypatch):
        monkeypatch.setattr(get_settings(), "environment", Environment.PRODUCTION)
        monkeypatch.setattr(get_settings().llm, "platform_budget_fail_open", True)
        await budget.assert_platform_within_budget(_broken_db())

    async def test_fails_open_in_development(self, platform_cap, monkeypatch):
        monkeypatch.setattr(get_settings(), "environment", Environment.DEVELOPMENT)
        await budget.assert_platform_within_budget(_broken_db())

    async def test_concurrent_calls_overshoot_is_a_soft_cap(self, platform_cap):
        """Both calls see spend < cap and pass; the cap is checked before a call, not during.

        Each call gets its OWN session (db=None path; a shared AsyncSession cannot run two
        statements concurrently, which would error and be hidden by the dev fail-open branch).
        """
        spend = {"value": 9.99}
        sessions: list[object] = []

        class _Session:
            async def __aenter__(self):
                sessions.append(self)
                return self

            async def __aexit__(self, *exc):
                return False

        async def slow_spend(_db):
            await asyncio.sleep(0)  # yield so the two checks genuinely interleave
            return spend["value"]

        with (
            patch("app.db.session.async_session_factory", new=lambda: _Session()),
            patch.object(budget, "platform_month_to_date_spend", new=slow_spend),
            patch.object(budget.logger, "warning") as warn,
        ):
            results = await asyncio.gather(
                budget.assert_platform_within_budget(),
                budget.assert_platform_within_budget(),
                return_exceptions=True,
            )
            warn.assert_not_called()  # the check really ran; it did not error and fail open
            assert results == [None, None]  # documented overshoot: one in-flight call each
            assert len(sessions) == 2 and sessions[0] is not sessions[1]
            spend["value"] = 10.49  # both in-flight calls landed
            with pytest.raises(LLMBudgetExceededError):
                await budget.assert_platform_within_budget()


class TestClientPlatformCheck:
    async def test_client_blocks_before_any_provider_call(self):
        client = LLMClient()
        with (
            patch(
                "app.core.llm.budget.assert_platform_within_budget",
                new=AsyncMock(side_effect=LLMBudgetExceededError(11.0, 10.0)),
            ),
            patch("litellm.acompletion", new=AsyncMock()) as completion,
        ):
            with pytest.raises(LLMBudgetExceededError):
                await client.complete("hi")
        completion.assert_not_awaited()

    async def test_checked_before_each_fallback_attempt(self):
        import litellm

        client = LLMClient()
        chain = client._get_model_chain(None)
        assert len(chain) >= 2
        check = AsyncMock(side_effect=[None, LLMBudgetExceededError(11.0, 10.0)])
        with (
            patch("app.core.llm.budget.assert_platform_within_budget", new=check),
            patch(
                "litellm.acompletion",
                new=AsyncMock(side_effect=litellm.APIError(500, "boom", "p", "m")),
            ) as completion,
        ):
            with pytest.raises(LLMBudgetExceededError):
                await client.complete("hi")
        assert check.await_count == 2
        assert completion.await_count == 1  # fallback never attempted once over the cap


class TestPlatformCeilingOnEverySpendPath:
    """assert_within_budget (agent/apply/review paths) also enforces the platform ceiling."""

    async def test_user_budget_check_also_enforces_platform_ceiling(
        self, db_session, platform_cap, monkeypatch
    ):
        await ensure_users(db_session, TEST_USER_ID, OTHER_USER)
        monkeypatch.setattr(get_settings().llm, "user_monthly_budget_usd", 50.0)
        db_session.add(_usage(OTHER_USER, 11.0, datetime.utcnow()))  # others spent the ceiling
        await db_session.commit()
        with pytest.raises(LLMBudgetExceededError) as ei:
            await budget.assert_within_budget(TEST_USER_ID, db_session)
        assert ei.value.code == "PLATFORM_BUDGET_EXCEEDED"

    async def test_platform_enforced_even_when_user_cap_disabled(
        self, db_session, platform_cap, monkeypatch
    ):
        monkeypatch.setattr(get_settings().llm, "user_monthly_budget_usd", 0.0)
        db_session.add(_usage(TEST_USER_ID, 11.0, datetime.utcnow()))
        await db_session.commit()
        with pytest.raises(LLMBudgetExceededError):
            await budget.assert_within_budget(TEST_USER_ID, db_session)

    async def test_client_does_not_double_check_platform_per_attempt(self, platform_cap):
        client = LLMClient(user_id=TEST_USER_ID)
        resp = MagicMock(usage=MagicMock(prompt_tokens=1, completion_tokens=1, total_tokens=2))
        resp.choices = [MagicMock(message=MagicMock(content="x"), finish_reason="stop")]
        plat = AsyncMock()
        with (
            patch("app.core.llm.budget.assert_platform_within_budget", new=plat),
            patch("app.core.llm.budget.assert_within_budget", new=AsyncMock()),
            patch("litellm.acompletion", new=AsyncMock(return_value=resp)),
            patch.object(client, "_persist_usage", AsyncMock()),
        ):
            await client.complete("hi", model="openai/gpt-4o")
        assert plat.await_count == 1
