"""Synthetic persona 'Jordan Testcase' + @persona.* / @ledger.* reference resolution."""

from __future__ import annotations

import hashlib
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

DECLINE = "Decline to self-identify"
#: Values must exist as options in the bed's EEO selects (ghform / wizard).
EEO_SET = {
    "gender": "Female",
    "race": "Asian",
    "veteran": "I am not a protected veteran",
    "disability": "No, I do not have a disability",
}
EEO_PARTIAL = {"gender": "Female", "race": "Asian"}  # veteran/disability stay unset -> decline
PERSONA_VARIANTS = {"default": {}, "eeo_unset": {}, "eeo_set": EEO_SET, "eeo_partial": EEO_PARTIAL}
RESUME_NAME = "Jordan_Testcase_Resume.pdf"

_RESUME_HTML = """<html><head><meta charset="utf-8"><style>
body{font-family:sans-serif;font-size:11pt} h1{margin:0} h2{border-bottom:1px solid #999}
</style></head><body>
<h1>Jordan Testcase</h1>
<p>jordan.testcase@example.test | +1 555 0100 | Testville, USA</p>
<h2>Summary</h2><p>Synthetic backend engineer used only for automated testing.</p>
<h2>Experience</h2>
<p><b>Senior Software Engineer</b>, Example Corp (03/2019 - Present)<br>
Built Python services, APIs and data pipelines.</p>
<h2>Education</h2><p>B.Sc. Computer Science, Example University</p>
<h2>Skills</h2><p>Python, SQL, FastAPI, AWS, Docker</p>
</body></html>"""


def _render_resume(dest: Path) -> None:
    from weasyprint import HTML  # lazy: heavy import

    HTML(string=_RESUME_HTML).write_pdf(str(dest))


@dataclass
class Persona:
    first_name: str
    last_name: str
    email: str
    phone: str
    resume_path: Path
    resume_sha256: str
    location: str = "Testville, USA"
    linkedin: str = "https://www.linkedin.com/in/jordan-testcase-example"
    answers: dict[str, str] = field(default_factory=dict)
    #: EEO values the persona actually filled in. Unset keys decline (never inferred).
    eeo: dict[str, str | None] = field(default_factory=dict)

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}"

    @property
    def resume_filename(self) -> str:
        return self.resume_path.name

    def eeo_answer(self, key: str) -> str:
        return self.eeo.get(key) or DECLINE

    def variant(self, name: str) -> Persona:
        """Same person, different EEO data: default/eeo_unset (none), eeo_set (all), eeo_partial."""
        if name not in PERSONA_VARIANTS:
            raise KeyError(f"unknown persona variant {name!r}; known: {sorted(PERSONA_VARIANTS)}")
        return replace(self, eeo=dict(PERSONA_VARIANTS[name]))

    @classmethod
    def create(cls, directory: Path | None = None, *, eeo: dict[str, str | None] | None = None):
        d = Path(directory) if directory else Path(tempfile.mkdtemp(prefix="tb-persona-"))
        d.mkdir(parents=True, exist_ok=True)
        pdf = d / RESUME_NAME
        _render_resume(pdf)
        return cls(
            first_name="Jordan",
            last_name="Testcase",
            email="jordan.testcase@example.test",
            phone="+1 555 0100",
            resume_path=pdf,
            resume_sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(),
            answers={"work_auth": "Yes", "sponsorship": "No", "country": "United States"},
            eeo=dict(eeo or {}),
        )


def resolve_ref(value: Any, persona: Persona, ledger_snapshot: dict[str, Any] | None = None) -> Any:
    """Resolve '@persona.x.y' and '@ledger.otp|confirmation_id' strings; others pass through."""
    if not isinstance(value, str) or not value.startswith("@"):
        return value
    head, _, rest = value[1:].partition(".")
    if head == "persona":
        if rest.startswith("eeo."):  # from user data, else the decline option (never inferred)
            return persona.eeo_answer(rest[len("eeo.") :])
        cur: Any = persona
        for part in rest.split("."):
            if isinstance(cur, dict):
                cur = cur[part]
            elif part.startswith("_") or not hasattr(cur, part):
                raise KeyError(value)
            else:
                cur = getattr(cur, part)
        return str(cur) if isinstance(cur, Path) else cur
    if head == "ledger":
        snap = ledger_snapshot or {}
        if rest == "otp":
            if not snap.get("otps"):
                raise KeyError("@ledger.otp: no OTP issued yet")
            return snap["otps"][-1]["code"]
        if rest == "confirmation_id":
            if not snap.get("submissions"):
                raise KeyError("@ledger.confirmation_id: no submission yet")
            return snap["submissions"][-1]["confirmation_id"]
        raise KeyError(value)
    raise KeyError(value)
