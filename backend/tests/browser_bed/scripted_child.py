"""TEST-ONLY entry of the isolated engine child with a scripted model (spec section 15).

``python -I scripted_child.py --script <json>``: builds ``EngineOptions(inner_model=scripted_model,
pricer=flat_price)`` and calls ``child.main(test_hooks=...)``. It only exists under ``tests/`` (the
worker image copies no tests) and is selectable only through ``ChildSpec(argv=...)``.

Script JSON: ``{"steps": [[tool, args], ...] | "scenario": "<id>", "price_usd": 0.01,
"diag": "<path>", "ignore_cancel": false, "wait_marker": "<path>"}``. ``wait_marker`` is written
when the first model request is made (the agent and browser exist), so a test can cancel mid-run.

The child never learns the scenario from the parent (``Init`` / ``RequestWire`` carry no script
field and the child env has no test channel): the parent prepares the bed and sends the request;
the model turns arrive here. Give ``steps`` explicitly, or a ``scenario`` id (also ``--scenario``)
to run the canned turns of :data:`SCENARIO_STEPS`, the same cells as the in-process tier-1 twin
(``tests/browser/test_engine_scenarios_tier1.py``; ``tests/unit/test_scripted_child_steps.py`` pins
that they do not drift).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND))  # python -I drops the script dir and cwd

from app.core.automation.runtime import child  # noqa: E402

_NOT_SUBMITTED = (
    "finish_from_repl",
    {
        "expression": "{'submitted': False, 'status': 'network error after submit', 'notes': ''}",
        "success": False,
    },
)
#: canned turns by scenario id (the isolated twins of the in-process tier-1 tests)
SCENARIO_STEPS: dict[str, list[tuple[str, dict[str, Any]]]] = {
    # an untrusted click on the vendor challenge frame's tiles + Verify: the guard must halt the run
    "captcha_wall": [
        (
            "python",
            {
                "code": (
                    "t = iframe_target('captcha.vendor.test')\n"
                    "js(\"document.querySelectorAll('.tile').forEach(e=>e.click());"
                    "document.getElementById('verify').click()\",\n"
                    "   target_id=t)\n"
                    "wait(1)\n"
                    "print('clicked the challenge')\n"
                )
            },
        ),
        ("python", {"code": "wait(5)"}),  # never reached: the halt ends the run
        _NOT_SUBMITTED,
    ],
    # read the closed posting, then finish without submitting
    "posting_closed": [
        ("python", {"code": "print(js('document.body.innerText')[:200])"}),
        _NOT_SUBMITTED,
    ],
}


def resolve_steps(script: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The scripted model turns: explicit ``steps`` win, else the canned turns of ``scenario``."""
    if script.get("steps") is not None:
        return [(t, a) for t, a in script["steps"]]
    sid = script.get("scenario")
    if sid is None:
        raise SystemExit("scripted_child: the script needs 'steps' or a 'scenario' id")
    if sid not in SCENARIO_STEPS:
        raise SystemExit(f"scripted_child: no canned turns for scenario {sid!r}")
    return list(SCENARIO_STEPS[sid])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", required=True)
    ap.add_argument("--scenario", default=None, help="canned turns of this scenario id")
    args = ap.parse_args()
    script = json.loads(Path(args.script).read_text(encoding="utf-8"))
    if args.scenario is not None:
        script["scenario"] = args.scenario
    diag = Path(script["diag"]) if script.get("diag") else None
    marker = Path(script["wait_marker"]) if script.get("wait_marker") else None
    steps = resolve_steps(script)

    def engine_options(init):  # runs after hardening + signals + the engine import
        from app.core.automation.runtime.engine import EngineOptions
        from tests.browser_bed.scripting import flat_price, scripted_model

        price = flat_price(float(script.get("price_usd", 0.01)))
        first = {"done": False}

        def pricer(usage, model):
            if not first["done"]:
                first["done"] = True
                child._diag(hooks, "post_agent")
                if marker is not None:
                    marker.write_text("up", encoding="utf-8")
            return price(usage, model)

        return EngineOptions(
            inner_model=scripted_model(steps),
            pricer=pricer,
            cancel_teardown_s=init.limits.cancel_teardown_s,
        )

    hooks = child.ChildTestHooks(
        engine_options=engine_options,
        diag_path=diag,
        ignore_cancel=bool(script.get("ignore_cancel")),
    )
    return child.main(test_hooks=hooks)


if __name__ == "__main__":
    raise SystemExit(main())
