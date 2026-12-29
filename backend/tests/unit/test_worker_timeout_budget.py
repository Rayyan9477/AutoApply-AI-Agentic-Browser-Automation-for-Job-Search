"""Cross-lane guard: the worker's job budget, the human-help wait and the reaper agree.

* A blocking ``request_human_help`` tool call may legitimately wait ``intervention_timeout_s``
  for a CAPTCHA/2FA answer. Arq's ``job_timeout`` cancels the whole apply job (marked FAILED "Apply
  cancelled (timeout)"), so it must cover one full human-help step plus an ordinary run.
* The reaper fails ``APPLYING`` rows untouched for ``APPLYING_STALE_AFTER``. A live run does
  not touch its row while applying, so that threshold must exceed ``job_timeout`` or the
  reaper would fail a run that is still in flight.
"""

from datetime import timedelta

from app.config.settings import get_settings
from app.services import reaper
from app.workers.tasks import WorkerSettings

# A typical browser-use step (LLM call + browser action) on a real page.
_TYPICAL_STEP_S = 20


def test_job_timeout_covers_a_human_help_step_plus_a_full_run() -> None:
    browser = get_settings().browser
    # browser-use 1.x has no step_timeout: a blocking human-help tool call waits at most
    # intervention_timeout_s, and the engine bounds the whole run by run_timeout_s plus the
    # human-wait allowance. job_timeout adds a 5 min pad on top of that (adoption plan 2.5).
    one_help_step = browser.intervention_timeout_s
    ordinary_run = browser.max_steps * _TYPICAL_STEP_S

    assert WorkerSettings.job_timeout >= one_help_step + ordinary_run
    assert (
        WorkerSettings.job_timeout == browser.run_timeout_s + browser.intervention_allowance_s + 300
    )


def test_reaper_never_fails_a_run_still_inside_job_timeout() -> None:
    assert timedelta(seconds=WorkerSettings.job_timeout) < reaper.APPLYING_STALE_AFTER
