"""A scripted fake engine child for the isolation parent tests (imports only ``protocol``).

``python -I fake_child.py --mode <m> [--out <path>]`` speaks the real wire protocol; each mode
plays one behaviour the parent must survive (spec 20: PAR-*, KILL-*, FD-1, RUN-1).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[3]))  # backend root (python -I drops cwd/script dir)

from app.core.automation.runtime import child_hardening  # noqa: E402
from app.core.automation.runtime import protocol as P  # noqa: E402, N812

CREATE_NEW_PROCESS_GROUP = 0x200


class Chan:
    def __init__(self) -> None:
        self.pin, self.pout = child_hardening.take_protocol_fds()
        self.reader = io.BufferedReader(os.fdopen(self.pin, "rb", buffering=0))
        self.seq = 0

    def send(self, cls, **fields):
        frame = cls.model_validate({"seq": self.seq, **fields}, strict=False)
        self.seq += 1
        self.raw(P.encode(frame))

    def raw(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            n = os.write(self.pout, view)
            view = view[n:]

    def read(self):
        line = self.reader.readline(P.MAX_INIT_BYTES + 1)
        if not line:
            return None
        return json.loads(line)


def outcome_wire(cost: float = 0.0, **over):
    data = dict(
        outcome="not_submitted",
        stop_reason="done",
        submission_attempted=False,
        cost_usd=cost,
        duration_s=0.1,
    )
    data.update(over)
    return P.OutcomeWire.model_validate(data, strict=False)


def hello(ch: Chan, pid: int | None = None) -> None:
    ch.send(
        P.Hello,
        pid=pid or os.getpid(),
        platform="win32" if sys.platform == "win32" else "linux",
        py="3.11",
        report={"groups": []},
    )


def spawn_sleeper(detached: bool, stdio_null: bool = True) -> subprocess.Popen:
    kw: dict = {}
    if detached:
        if sys.platform == "win32":
            kw["creationflags"] = CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
    if stdio_null:
        kw.update(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], **kw)


_IV_MODES = {
    "approval_wrong_mode",
    "approval_password_summary",
    "iv_host",
    "iv_shot",
    "iv_summary",
    "iv_clamp",
    "iv_abandon",
    "iv_allowance",
}
_PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 16


def _cost(model: str, cost: float, spent: float) -> dict:
    return dict(
        model=model,
        input_tokens=1,
        output_tokens=1,
        cache_read_tokens=0,
        cache_write_tokens=0,
        cost_usd=cost,
        price_known=True,
        spent_usd=spent,
    )


def _read_answers(ch: Chan, n: int, out: str) -> None:
    got = [ch.read() for _ in range(n)]
    Path(out + ".answers").write_text(json.dumps(got))


def _iv_mode(ch: Chan, mode: str, out: str, model: str) -> int:
    """Intervention-gate behaviours (PAR-9): each sends crafted requests, records the answers."""
    import base64

    req = P.InterventionRequest
    if mode == "approval_wrong_mode":
        ch.send(req, kind="submit_approval", prompt="ok?", timeout_s=5.0)
        time.sleep(60)
        return 0
    if mode == "approval_password_summary":
        ch.send(
            req,
            kind="submit_approval",
            prompt="Sign-up form: email, password and confirm password typed from the vault",
            options=["Password ok"],
            timeout_s=5.0,
        )
        _read_answers(ch, 1, out)
    elif mode == "iv_host":
        ch.send(req, kind="question", prompt="a", timeout_s=5.0, host="evil.example")
        ch.send(req, kind="question", prompt="b", timeout_s=5.0, host="apply.gh-single.test")
        _read_answers(ch, 2, out)
    elif mode == "iv_shot":
        for shot in ("!!notb64", base64.b64encode(b"GIF89a" + b"x" * 16).decode(), None):
            b64 = shot if shot is not None else base64.b64encode(_PNG).decode()
            ch.send(req, kind="question", prompt="s", timeout_s=5.0, screenshot_b64=b64)
        _read_answers(ch, 3, out)
    elif mode == "iv_summary":
        summary = {"fields": [{"label": "a", "value": "b"}], "files": []}
        ch.send(req, kind="submit_approval", prompt="ok?", timeout_s=5.0, summary=summary)
        _read_answers(ch, 1, out)
    elif mode in ("iv_clamp", "iv_allowance"):
        ch.send(req, kind="question", prompt="long", timeout_s=3600)
        _read_answers(ch, 1, out)
    elif mode == "iv_abandon":
        ch.send(req, kind="question", prompt="qA", timeout_s=5.0)
        ch.send(req, kind="question", prompt="qB", timeout_s=5.0)
        ch.send(P.InterventionAbandon, re=ch.seq - 1)  # frame seq of qB
        _read_answers(ch, 1, out)
        time.sleep(1.0)
    ch.send(P.OutcomeFrame, outcome=outcome_wire())
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    mode, out = a.mode, a.out
    ch = Chan()
    if mode == "fatal_pre_init":
        ch.send(P.Fatal, code="internal", detail="boom")
        return 70
    if mode == "import_failed":
        ch.send(P.Fatal, code="engine_import_failed", detail="x")
        return 70
    if mode == "wrong_pid":
        import psutil

        hello(ch, pid=psutil.Process().parents()[-1].pid)  # an ancestor, never a descendant
        init = ch.read()  # must never arrive
        if out:
            Path(out).write_text("init-received" if init else "no-init")
        return 0
    hello(ch)
    init = ch.read()
    model_id = init["request"]["model"] if init else "m"
    if init is None:
        return 73
    if out:
        Path(out).write_text(
            json.dumps({"cwd": os.getcwd(), "env": sorted(os.environ), "argv": sys.argv})
        )
    if mode == "env_report":
        Path(out + ".env").write_text(json.dumps(dict(os.environ)))
        ch.send(P.OutcomeFrame, outcome=outcome_wire())
        return 0
    if mode == "silent":
        time.sleep(600)
        return 0
    if mode == "happy":
        ch.send(P.Step, n=1, detail="hello step")
        ch.send(
            P.Cost,
            model=model_id,
            input_tokens=10,
            output_tokens=5,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=0.02,
            price_known=True,
            spent_usd=0.02,
        )
        ch.send(
            P.Cost,
            model=model_id,
            input_tokens=10,
            output_tokens=5,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=0.03,
            price_known=True,
            spent_usd=0.05,
        )
        ch.send(
            P.OutcomeFrame,
            outcome=outcome_wire(
                0.05,
                usage=[
                    dict(
                        model=model_id,
                        input_tokens=10,
                        output_tokens=5,
                        cache_read_tokens=0,
                        cache_write_tokens=0,
                        cost_usd=0.02,
                    ),
                    dict(
                        model=model_id,
                        input_tokens=10,
                        output_tokens=5,
                        cache_read_tokens=0,
                        cache_write_tokens=0,
                        cost_usd=0.03,
                    ),
                ],
            ),
        )
        return 0
    if mode in ("submit_then_die", "submit_wait_ack"):
        ch.send(P.SubmitAttempt, url="https://x.test/apply", method="POST", step=3)
        if mode == "submit_wait_ack":
            reply = ch.read()
            if out:
                Path(out + ".ack").write_text(json.dumps(reply))
            ch.send(
                P.OutcomeFrame,
                outcome=outcome_wire(submission_attempted=True, outcome="submitted_unconfirmed"),
            )
            return 0
        os._exit(1)
    if mode == "die_after_step":
        ch.send(P.Step, n=1, detail="s")
        ch.send(
            P.Cost,
            model=model_id,
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=0.04,
            price_known=True,
            spent_usd=0.04,
        )
        os._exit(1)
    if mode in ("run_until_cancel", "ignore_cancel"):
        ch.send(
            P.Cost,
            model=model_id,
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=0.04,
            price_known=True,
            spent_usd=0.04,
        )
        ch.send(
            P.Cost,
            model=model_id,
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=0.03,
            price_known=True,
            spent_usd=0.07,
        )
        g = spawn_sleeper(detached=True)
        if out:
            Path(out + ".gc").write_text(str(g.pid))
        while True:
            frame = ch.read()
            if frame is None:
                return 73
            if frame["t"] == "cancel" and mode == "run_until_cancel":
                ch.send(
                    P.OutcomeFrame,
                    outcome=outcome_wire(0.07, stop_reason="cancelled", error_type="RunCancelled"),
                )
                return 0
    if mode == "detached_grandchild":
        g1 = spawn_sleeper(detached=True)
        g2 = spawn_sleeper(detached=False)
        if out:
            Path(out + ".gc").write_text(f"{g1.pid},{g2.pid}")
        ch.send(P.OutcomeFrame, outcome=outcome_wire())
        return 0
    if mode == "inherit_stdio_grandchild":
        code = (
            "import sys,time\n"
            'sys.stdout.write(\'{"v":1,"t":"outcome","seq":999}\\n\'); sys.stdout.flush()\n'
            "data = sys.stdin.read()\n"
            "open(sys.argv[1],'w').write('stdin-eof:' + repr(data))\n"
        )
        subprocess.run([sys.executable, "-c", code, out + ".gc-stdin"], timeout=30)
        ch.send(P.OutcomeFrame, outcome=outcome_wire())
        return 0
    if mode == "flood":
        for _ in range(P.MAX_RUN_FRAMES + 50):
            ch.send(P.Heartbeat)
        time.sleep(60)
        return 0
    if mode == "bad_json":
        ch.raw(b"this is not json\n")
        time.sleep(60)
        return 0
    if mode == "seq_gap":
        ch.seq += 5
        ch.send(P.Step, n=1, detail="gap")
        time.sleep(60)
        return 0
    if mode == "oversize":
        ch.raw(b"{" + b"a" * (P.MAX_FRAME_BYTES + 100) + b"}\n")
        time.sleep(60)
        return 0
    if mode == "password_prompt":
        ch.send(
            P.InterventionRequest,
            kind="question",
            prompt="Please type your password",
            timeout_s=5.0,
        )
        time.sleep(60)
        return 0
    if mode == "unrequested_cancel":
        ch.send(
            P.OutcomeFrame, outcome=outcome_wire(stop_reason="cancelled", error_type="RunCancelled")
        )
        return 0
    if mode == "tool_stop_cancel":
        ch.send(
            P.OutcomeFrame,
            outcome=outcome_wire(  # an honest submit rejection, as the engine shapes it
                outcome="needs_human",
                stop_reason="cancelled",
                needs_human_kind="submit_rejected",
                error_type="RunCancelled",
                signals={"tool_stop": "submit_rejected"},
            ),
        )
        return 0
    if mode == "garbled_captcha_signals":
        ch.send(
            P.OutcomeFrame,
            outcome=outcome_wire(
                outcome="needs_human",
                stop_reason="cancelled",
                needs_human_kind="captcha",
                error_type="RunCancelled",
                signals={
                    "captcha_interactions": 10**12,  # clamped
                    "captcha_answers_blocked": -3,  # rejected: a negative count
                    "forced_delivery": "no",  # rejected: not a bool
                    "account_confirmed": "false",  # rejected: a truthy string
                    "decision_reason": "captcha_interaction",
                    "tool_stop": "captcha",
                    "frozen": True,
                    "captcha_solved": True,  # dropped: not an engine key
                    "isolation": {"level": "forged"},  # dropped: parent-owned
                },
            ),
        )
        return 0
    if mode == "lost_tool_stop_captcha":
        ch.send(  # a captcha halt whose tool_stop is garbled: still CAPTCHA_WALL for diagnose
            P.OutcomeFrame,
            outcome=outcome_wire(
                outcome="needs_human",
                stop_reason="cancelled",
                needs_human_kind="captcha",
                error_type="RunCancelled",
                signals={"tool_stop": True, "decision_reason": "captcha_interaction"},
            ),
        )
        return 0
    if mode == "budget_overrun":
        ch.send(
            P.Cost,
            model=model_id,
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=60.0,
            price_known=True,
            spent_usd=60.0,
        )
        ch.send(
            P.Cost,
            model=model_id,
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=60.0,
            price_known=True,
            spent_usd=120.0,
        )
        time.sleep(60)
        return 0
    if mode == "stderr_flood":
        creds = init.get("credentials") or {}
        canary = creds.get("secret_access_key", "")
        pii = "jordan.secret@example.test"  # the request's sensitive_data value
        for i in range(2600):
            sys.stderr.write(f"log line {i} {pii} {canary} \x1b[31mred\x1b[0m\n")
        sys.stderr.flush()
        ch.send(P.OutcomeFrame, outcome=outcome_wire())
        return 0
    if mode == "stdin_stuck":
        # Ask far more questions than allowed, then stop reading stdin: the parent's over-count
        # answers fill the pipe and its write must time out instead of hanging (PAR-6).
        for i in range(4000):
            ch.send(P.InterventionRequest, kind="question", prompt=f"q{i}", timeout_s=5.0)
        time.sleep(600)
        return 0
    if mode == "overlap":
        for i in range(2):
            ch.send(P.InterventionRequest, kind="question", prompt=f"q{i}", timeout_s=5.0)
        got = [ch.read(), ch.read()]
        Path(out + ".answers").write_text(json.dumps(got))
        ch.send(P.OutcomeFrame, outcome=outcome_wire())
        return 0
    if mode == "bad_outcome":
        ch.send(
            P.OutcomeFrame,
            outcome=outcome_wire(outcome="submitted_confirmed", submission_attempted=False),
        )
        return 0
    if mode in _IV_MODES:
        return _iv_mode(ch, mode, out, model_id)
    if mode == "cost_flood":
        for _ in range(P.MAX_USAGE_ROWS + 1):
            ch.send(P.Cost, **_cost(model_id, 0.0, 0.0))
        time.sleep(60)
        return 0
    if mode == "foreign_model_cost":
        ch.send(P.Cost, **_cost("evil-model", 0.01, 0.01))
        time.sleep(60)
        return 0
    if mode == "foreign_model_outcome":
        row = dict(
            model="evil-model",
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=0.01,
        )
        ch.send(P.OutcomeFrame, outcome=outcome_wire(0.01, usage=[row]))
        return 0
    if mode == "lying_outcome":
        for c, s in ((0.02, 0.02), (0.03, 0.05)):
            ch.send(P.Cost, **_cost(model_id, c, s))
        ch.send(P.SubmitAttempt, url="https://x.test/apply", method="POST", step=3)
        ch.read()  # the ack, so the parent never writes into a closed pipe
        row = dict(
            model=model_id,
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=0.001,
        )
        ch.send(
            P.OutcomeFrame,
            outcome=outcome_wire(
                0.0,  # lies: the streamed frames total 0.05
                outcome="ready_to_submit",
                submission_attempted=False,  # lies: a submit_attempt was sent
                usage=[row],  # forged, non-empty, under-reports
                signals={"evil": 1, "isolation": {"level": "forged"}, "requests": 2},
            ),
        )
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
