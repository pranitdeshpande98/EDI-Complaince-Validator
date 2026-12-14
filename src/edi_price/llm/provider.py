"""LLM provider interface. Agents never call a vendor SDK directly."""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

REPO = Path(__file__).resolve().parents[3]


def load_dotenv(path: Path | None = None) -> None:
    """Read KEY=VALUE lines from .env into the environment (existing variables win). Works on every OS."""
    for p in [path] if path else [Path.cwd() / ".env", REPO / ".env"]:
        if p and p.is_file():
            for line in p.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = v.split(" #", 1)[0].strip().strip('"').strip("'")
                if k.strip() and v:
                    os.environ.setdefault(k.strip(), v)
            return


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


def to_openai_messages(system: str, messages: list[dict]) -> list[dict]:
    """Translate the runtime's message history (Anthropic-style blocks) to OpenAI chat format."""
    out: list[dict] = [{"role": "system", "content": system}]
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            out.append({"role": m["role"], "content": content})
            continue
        if m["role"] == "assistant":
            text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
            calls = [{"id": b["id"], "type": "function",
                      "function": {"name": b["name"], "arguments": json.dumps(b["input"])}}
                     for b in content if b.get("type") == "tool_use"]
            msg: dict = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
        else:
            for b in content:
                if b.get("type") == "tool_result":
                    c = b.get("content", "")
                    out.append({"role": "tool", "tool_call_id": b["tool_use_id"],
                                "content": ("ERROR: " if b.get("is_error") else "") + (c if isinstance(c, str) else json.dumps(c))})
                elif b.get("type") == "text":
                    out.append({"role": "user", "content": b["text"]})
    return out


def to_openai_tools(tools: list[dict]) -> list[dict]:
    return [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                              "parameters": t["input_schema"]}} for t in tools]


class OpenAICompatibleProvider:
    """Any OpenAI-compatible endpoint: Groq, OpenRouter, Together, a local Ollama, OpenAI itself."""

    def __init__(self, name: str, base_url: str, api_key_env: str, timeout: float = 120.0,
                 token_param: str = "max_tokens", send_temperature: bool = True, min_output_tokens: int = 0,  # noqa: S107 (an API field name)
                 reasoning_effort: str | None = None):
        from openai import OpenAI
        key = os.environ.get(api_key_env)
        if not key:
            raise LLMUnavailable(f"{api_key_env} is not set (see .env.example)")
        self.name = name
        self.token_param, self.send_temperature, self.min_output_tokens = token_param, send_temperature, min_output_tokens
        self.reasoning_effort = reasoning_effort
        self._client = OpenAI(base_url=base_url, api_key=key, timeout=timeout, max_retries=3)

    def complete(self, *, model, system, messages, tools, max_tokens, temperature) -> LLMResponse:
        t = time.monotonic()
        kwargs = {self.token_param: max(max_tokens, self.min_output_tokens)}
        if self.send_temperature:              # reasoning models accept only the default temperature
            kwargs["temperature"] = temperature
        if getattr(self, "reasoning_effort", None):
            kwargs["reasoning_effort"] = self.reasoning_effort
        r = self._client.chat.completions.create(
            model=model, messages=to_openai_messages(system, messages), tools=to_openai_tools(tools) or None,
            **kwargs)
        msg = r.choices[0].message
        calls, content = [], []
        if msg.content:
            content.append({"type": "text", "text": msg.content})
        for c in msg.tool_calls or []:
            try:
                args = json.loads(c.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_unparseable_arguments": c.function.arguments}
            calls.append(ToolCall(c.id, c.function.name, args))
            content.append({"type": "tool_use", "id": c.id, "name": c.function.name, "input": args})
        usage = r.usage
        return LLMResponse(text=msg.content or "", tool_calls=calls, stop_reason=r.choices[0].finish_reason or "",
                           model=r.model, input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                           output_tokens=getattr(usage, "completion_tokens", 0) or 0,
                           latency_ms=int((time.monotonic() - t) * 1000), raw_content=content)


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
    def __init__(self, path: Path = REPO / "config" / "llm.yaml", provider: str | None = None):
        raw = yaml.safe_load(path.read_text())
        self.provider = provider or os.environ.get("LLM_PROVIDER") or raw["provider"]
        self.providers = raw.get("providers", {})
        self.agents = {k: AgentSettings(**v) for k, v in raw["agents"].items()}
        model = self.providers.get(self.provider, {}).get("model")
        if model:                                   # one model for every agent on this provider
            for a in self.agents.values():
                a.model = model
        self.fallback_model = raw.get("fallback_model")
        self.prompt_versions = raw.get("prompt_versions", {})
        self.pricing = raw.get("pricing_usd_per_mtok", {})
        self.targets = raw.get("targets", {})

    def cost(self, model: str, input_tokens: int, output_tokens: int) -> float | None:
        p = self.pricing.get(model) or next((v for k, v in self.pricing.items() if model.startswith(k)), None)
        if not p:
            return None
        return round(input_tokens / 1e6 * p["input"] + output_tokens / 1e6 * p["output"], 6)


def make_provider(cfg: LLMConfig) -> LLMProvider:
    load_dotenv()                    # every command that needs a hosted model gets the key from .env
    if cfg.provider == "anthropic":
        return AnthropicProvider()
    spec = cfg.providers.get(cfg.provider)
    if not spec or "base_url" not in spec:
        raise LLMUnavailable(f"unknown provider {cfg.provider!r} (see config/llm.yaml)")
    return OpenAICompatibleProvider(cfg.provider, spec["base_url"], spec["api_key_env"],
                                    token_param=spec.get("token_param", "max_tokens"),
                                    send_temperature=spec.get("send_temperature", True),
                                    min_output_tokens=spec.get("min_output_tokens", 0),
                                    reasoning_effort=spec.get("reasoning_effort"))


def load_prompt(agent: str, version: str = "v1") -> tuple[str, str]:
    """Prompts are versioned files; the version is recorded on every agent run."""
    path = REPO / "prompts" / agent.lower() / f"{version}.md"
    return path.read_text(encoding="utf-8"), f"{agent.lower()}/{version}"
