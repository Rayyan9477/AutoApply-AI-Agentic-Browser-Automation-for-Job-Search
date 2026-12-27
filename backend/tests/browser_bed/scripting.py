"""Scripted pydantic-ai ``FunctionModel`` turns (no pytest import: the isolated child loads it).

Same behaviour as ``tests/unit/engine_support.scripted_model`` (that module should re-export
these two names; it is another lane's file).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage


def scripted_model(
    steps: Sequence[tuple[str, Any]],
    *,
    usage: RequestUsage | None = None,
    name: str = "us.anthropic.claude-sonnet-4-6",
) -> FunctionModel:
    """Turn n plays ``steps[min(n, last)]`` (one tool call per turn); each response costs ``usage``."""
    use = usage or RequestUsage(input_tokens=1000, output_tokens=100)

    def respond(messages: list[Any], info: AgentInfo) -> ModelResponse:
        n = sum(isinstance(m, ModelResponse) for m in messages)
        if "Budget nearly exhausted" in repr(messages[-1]):  # the library's delivery-only turn
            args = {
                "expression": "{'submitted': False, 'status': 'out of time', 'notes': ''}",
                "success": False,
            }
            return ModelResponse(parts=[ToolCallPart("finish_from_repl", args)], usage=use)
        tool, args = steps[min(n, len(steps) - 1)]
        args = args() if callable(args) else args
        if tool == "":
            return ModelResponse(parts=[TextPart("...")], usage=use)
        if tool == "multi":  # several tool calls in ONE response: args = [(tool, args), ...]
            return ModelResponse(parts=[ToolCallPart(t, a) for t, a in args], usage=use)
        return ModelResponse(parts=[ToolCallPart(tool, args)], usage=use)

    return FunctionModel(respond, model_name=name)


def flat_price(usd: float) -> Callable[[Any, str], float]:
    return lambda usage, model: usd
