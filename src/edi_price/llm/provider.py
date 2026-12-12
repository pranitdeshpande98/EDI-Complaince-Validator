"""LLM provider interface. Agents never call a vendor SDK directly."""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

REPO = Path(__file__).resolve().parents[3]


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall]
    stop_reason: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    raw_content: list[dict] = field(default_factory=list)   # assistant message content, for the next turn


class LLMProvider(Protocol):
    name: str

    def complete(self, *, model: str, system: str, messages: list[dict], tools: list[dict],
                 max_tokens: int, temperature: float) -> LLMResponse: ...


class LLMUnavailable(RuntimeError):
    pass


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str | None = None, timeout: float = 60.0):
        import anthropic
        key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise LLMUnavailable("ANTHROPIC_API_KEY is not set (see .env.example)")
        self._client = anthropic.Anthropic(api_key=key, timeout=timeout, max_retries=3)

    def complete(self, *, model, system, messages, tools, max_tokens, temperature) -> LLMResponse:
        t = time.monotonic()
        r = self._client.messages.create(model=model, system=system, messages=messages, tools=tools,
                                         max_tokens=max_tokens, temperature=temperature)
        content = [b.model_dump(exclude_none=True) for b in r.content]
        return LLMResponse(
            text="".join(b.text for b in r.content if b.type == "text"),
            tool_calls=[ToolCall(b.id, b.name, b.input) for b in r.content if b.type == "tool_use"],
            stop_reason=r.stop_reason, model=r.model, input_tokens=r.usage.input_tokens,
            output_tokens=r.usage.output_tokens, latency_ms=int((time.monotonic() - t) * 1000),
            raw_content=content)


class ScriptedProvider:
    """Deterministic provider for tests: a function decides the next response from the conversation."""
    name = "scripted"

    def __init__(self, script: Callable[[str, list[dict], list[dict]], LLMResponse]):
        self.script = script
        self.calls: list[dict[str, Any]] = []

    def complete(self, *, model, system, messages, tools, max_tokens, temperature) -> LLMResponse:
        self.calls.append({"model": model, "system": system, "messages": messages, "tools": [t["name"] for t in tools]})
        return self.script(system, messages, tools)


def tool_response(name: str, args: dict, call_id: str = "call_1", model: str = "scripted") -> LLMResponse:
    return LLMResponse(text="", tool_calls=[ToolCall(call_id, name, args)], stop_reason="tool_use", model=model,
                       raw_content=[{"type": "tool_use", "id": call_id, "name": name, "input": args}])


@dataclass
class AgentSettings:
    model: str
    max_tokens: int
    temperature: float


class LLMConfig:
    def __init__(self, path: Path = REPO / "config" / "llm.yaml"):
        raw = yaml.safe_load(path.read_text())
        self.provider = raw["provider"]
        self.agents = {k: AgentSettings(**v) for k, v in raw["agents"].items()}
        self.fallback_model = raw.get("fallback_model")
        self.pricing = raw.get("pricing_usd_per_mtok", {})
        self.targets = raw.get("targets", {})

    def cost(self, model: str, input_tokens: int, output_tokens: int) -> float | None:
        p = self.pricing.get(model) or next((v for k, v in self.pricing.items() if model.startswith(k)), None)
        if not p:
            return None
        return round(input_tokens / 1e6 * p["input"] + output_tokens / 1e6 * p["output"], 6)


def load_prompt(agent: str, version: str = "v1") -> tuple[str, str]:
    """Prompts are versioned files; the version is recorded on every agent run."""
    path = REPO / "prompts" / agent.lower() / f"{version}.md"
    return path.read_text(encoding="utf-8"), f"{agent.lower()}/{version}"
