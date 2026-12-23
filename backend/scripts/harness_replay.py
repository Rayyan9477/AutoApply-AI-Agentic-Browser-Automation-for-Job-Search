"""Offline harness replay: re-run diagnose + the evidence verdict over a labeled set.

    python -m scripts.harness_replay tests/browser_bed/labels.yaml [--json]

No browser, no database, no LLM: it replays the PURE parts of the harness (``diagnose`` and
``evidence_verdict.assess``) so every change to the taxonomy or verdict rules is checked against
labeled outcomes. Exit code 0 = every label matched, 1 = at least one mismatch, 2 = bad input.

Labels file (YAML or JSON): a list of cases, or ``{labels: [...]}``::

    - id: wd_domain_block
      signals: {errors: ["PermissionError: blocked: evil.test is not in allowed_domains"]}
      # OR a stored artifact (json / json.gz, relative to the labels file):
      # signals_file: runs/wd_domain_block.json  # {"signals": {}, "outcome": "", "evidence": {}}
      outcome: null                 # optional engine outcome
      stop_reason: null             # optional engine stop reason (live review passes it too)
      platform: null                # optional platform
      expect:
        failure_class: domain_blocked   # optional; "none" asserts a successful run (no diagnosis)
        verdict: failed                 # optional; success | partial | failed | needs_llm

``needs_llm`` is the expected value when the sources disagree (the live pipeline would call the LLM
judge there; replay never does).
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.harness.classify import classify
from app.core.harness.evidence_verdict import EvidenceInputs, assess

NEEDS_LLM = "needs_llm"


@dataclass
class ReplayReport:
    total: int = 0
    matched: int = 0
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)

    @property
    def accuracy(self) -> float:
        return self.matched / self.total if self.total else 1.0


def _load_json(path: Path) -> dict[str, Any]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:  # type: ignore[operator]
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def _case_inputs(
    case: dict[str, Any], base_dir: Path
) -> tuple[dict[str, Any], str | None, dict[str, Any]]:
    signals: dict[str, Any] = dict(case.get("signals") or {})
    outcome = case.get("outcome")
    evidence: dict[str, Any] = dict(case.get("evidence") or {})
    stored = case.get("signals_file")
    if stored:
        blob = _load_json(base_dir / stored)
        signals = {**(blob.get("signals") or {}), **signals}
        outcome = outcome or blob.get("outcome")
        evidence = {**(blob.get("evidence") or {}), **evidence}
    return signals, outcome, evidence


def evaluate(case: dict[str, Any], base_dir: Path) -> dict[str, Any]:
    """What the pure harness says about one case: ``{verdict, failure_class, source}``."""
    signals, outcome, evidence = _case_inputs(case, base_dir)
    ev = assess(EvidenceInputs.from_signals(signals, outcome=outcome, evidence=evidence))
    verdict = NEEDS_LLM if ev.needs_llm else ev.verdict.value
    failure_class: str | None = None
    diag = classify(
        signals,
        ev,
        outcome=outcome,
        stop_reason=case.get("stop_reason"),
        platform=case.get("platform"),
    )
    if diag is not None:
        failure_class = diag.failure_class.value
    return {"verdict": verdict, "failure_class": failure_class, "source": ev.source}


def _matches(expect: dict[str, Any], got: dict[str, Any]) -> bool:
    for key, want in expect.items():
        if str(want).lower() == "none":
            want = None
        have = got.get(key)
        if (None if have is None else str(have)) != (None if want is None else str(want)):
            return False
    return True


def replay(labels: list[dict[str, Any]], *, base_dir: Path | None = None) -> ReplayReport:
    base = base_dir or Path.cwd()
    report = ReplayReport()
    for i, case in enumerate(labels):
        got = evaluate(case, base)
        expect = case.get("expect") or {}
        ok = _matches(expect, got)
        report.total += 1
        report.matched += ok
        row = {"id": case.get("id", f"case-{i}"), "ok": ok, "expect": expect, "got": got}
        report.rows.append(row)
        if not ok:
            report.mismatches.append(row)
    return report


def _read_labels(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        data = json.loads(text)
    else:
        try:
            import yaml
        except ImportError as exc:  # PyYAML ships with uvicorn[standard]
            raise SystemExit("PyYAML is required for .yaml labels (or pass a .json file)") from exc
        data = yaml.safe_load(text)
    if isinstance(data, dict):
        data = data.get("labels")
    if not isinstance(data, list) or not all(isinstance(c, dict) for c in data):
        raise SystemExit(f"{path}: expected a list of label cases")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay diagnose + evidence verdict over labels")
    parser.add_argument("labels", help="path to the labels file (yaml or json)")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)

    path = Path(args.labels)
    if not path.is_file():
        raise SystemExit(f"labels file not found: {path}")
    report = replay(_read_labels(path), base_dir=path.parent)

    if args.json:
        print(
            json.dumps(
                {"total": report.total, "matched": report.matched, "rows": report.rows}, indent=2
            )
        )
    else:
        for row in report.rows:
            mark = "ok  " if row["ok"] else "FAIL"
            print(f"{mark} {row['id']}: got {row['got']['verdict']}/{row['got']['failure_class']}")
        for row in report.mismatches:
            print(f"  mismatch {row['id']}: expected {row['expect']} got {row['got']}")
        print(f"{report.matched}/{report.total} labels matched ({report.accuracy:.0%})")
    return 0 if not report.mismatches else 1


if __name__ == "__main__":
    sys.exit(main())
