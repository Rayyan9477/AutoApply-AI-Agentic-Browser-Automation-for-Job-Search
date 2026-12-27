"""Board-platform parsers accept browser-use 0.11.5's ``final_result()`` string.

``BrowserAgent.run`` now returns ``history.final_result()`` (a ``str``), so the platform
parsers must decode JSON text, including the fenced/prose-wrapped JSON LLMs often emit.
"""

from __future__ import annotations

import pytest

from app.core.automation.platforms.base import coerce_agent_dict, coerce_agent_list
from app.core.automation.platforms.glassdoor import GlassdoorPlatform
from app.core.automation.platforms.indeed import IndeedPlatform
from app.core.automation.platforms.linkedin import LinkedInPlatform

_PLATFORMS = [LinkedInPlatform, IndeedPlatform, GlassdoorPlatform]


class TestCoerceAgentList:
    def test_plain_json_array_string(self):
        assert coerce_agent_list('[{"id": "1"}]') == [{"id": "1"}]

    def test_fenced_json_array_string(self):
        text = '```json\n[{"id": "1"}, {"id": "2"}]\n```'
        assert coerce_agent_list(text) == [{"id": "1"}, {"id": "2"}]

    def test_array_embedded_in_prose(self):
        text = 'Here are the jobs I found: [{"id": "7"}] Let me know if you need more.'
        assert coerce_agent_list(text) == [{"id": "7"}]

    def test_object_wrapping_list(self):
        assert coerce_agent_list('{"jobs": [{"id": "1"}]}') == [{"id": "1"}]

    def test_non_json_text_yields_empty(self):
        assert coerce_agent_list("I could not find any jobs.") == []

    def test_none_yields_empty(self):
        assert coerce_agent_list(None) == []


class TestCoerceAgentDict:
    def test_dict_passes_through(self):
        assert coerce_agent_dict({"id": "1"}) == {"id": "1"}

    def test_json_object_string(self):
        assert coerce_agent_dict('```\n{"id": "9", "title": "Dev"}\n```') == {
            "id": "9",
            "title": "Dev",
        }

    def test_non_object_yields_none(self):
        assert coerce_agent_dict("[1, 2]") is None
        assert coerce_agent_dict(None) is None


@pytest.mark.parametrize("platform_cls", _PLATFORMS)
def test_search_results_parse_from_final_result_string(platform_cls):
    platform = platform_cls()
    raw = '[{"id": "a1", "title": "Python Dev", "company": "Acme", "url": "https://x/a1"}]'

    listings = platform._parse_search_results(raw, "python")

    assert [(j.platform, j.platform_job_id, j.title) for j in listings] == [
        (platform.name, "a1", "Python Dev")
    ]


@pytest.mark.parametrize("platform_cls", _PLATFORMS)
def test_job_details_parse_from_final_result_string(platform_cls):
    platform = platform_cls()
    raw = '{"id": "d1", "title": "Data Eng", "company": "Beta", "description": "SQL"}'

    listing = platform._parse_job_details(raw, "https://x/d1")

    assert listing is not None
    assert (listing.title, listing.company, listing.url) == ("Data Eng", "Beta", "https://x/d1")
