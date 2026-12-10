"""Apply-pipeline exceptions, importable without the DB or ``browser_use`` (isolation uses them).

``apply.py`` re-exports every name, so existing imports keep working.
"""

from __future__ import annotations


class ApplyPrerequisiteError(Exception):
    """A required input is missing (no resume, bad URL, no engine): setup needed, not retryable."""


class IsolationUnavailable(ApplyPrerequisiteError):  # noqa: N818 - public name in the plan
    """The configured isolation mode cannot run the engine (preflight or child check failed).

    Raised only BEFORE ``init`` is written to a child: nothing ran and nothing was spent.
    """


class EngineUnavailable(ApplyPrerequisiteError):  # noqa: N818
    """The browser engine module is not installed in this build."""


class TransientApplyError(Exception):
    """A retryable apply failure (network blip, rate limit): nothing was submitted."""


class SlotWaitTimeout(TransientApplyError):  # noqa: N818
    """No engine UID slot became free in time: a capacity shortage, never a permanent failure.

    Raised before ``init`` is written to a child (nothing ran, nothing was spent). The worker must
    defer the job (Arq ``Retry``) on its own wall-clock budget (the pacing bound), NOT count it
    toward ``MAX_TRIES`` of the transient-error counter, so a slot wait alone never fails the
    application. It subclasses ``TransientApplyError`` only so ``_drive`` re-raises it uncaught;
    ``tasks._claim_and_run`` must catch it BEFORE ``TransientApplyError`` (see the A2 spec).
    """
