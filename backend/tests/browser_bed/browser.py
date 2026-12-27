"""Chromium launcher for the bed: bundled Chromium, else installed Chrome/Edge channel."""

from __future__ import annotations

from typing import Any

from .fixtures import browser_args


def launch_chromium(playwright: Any, port: int, headless: bool = True) -> Any:
    errors: list[str] = []
    for kw in ({}, {"channel": "chrome"}, {"channel": "msedge"}):
        try:
            return playwright.chromium.launch(headless=headless, args=browser_args(port), **kw)
        except Exception as exc:
            errors.append(f"{kw or 'bundled'}: {str(exc).splitlines()[0]}")
    raise RuntimeError("no usable Chromium/Chrome/Edge: " + "; ".join(errors))
