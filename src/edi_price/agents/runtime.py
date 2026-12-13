"""Agent runtime: tool-use loop with a per-agent allowlist, run limits and a typed final output.

The runtime, not the model, decides which tools exist. A call to a tool outside the allowlist is
refused and recorded. The final answer must come through the agent's submit tool and validate
against its Pydantic contract; one re-ask is allowed, then the run fails.
"""
from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ValidationError

from edi_price.domain.tools import RUN_LIMITS, TOOL_ALLOWLIST
from edi_price.llm.provider import AgentSettings, LLMConfig, LLMProvider
from edi_price.obs.tracing import span


def _json(o: Any) -> Any:
    if isinstance(o, BaseModel):
        return o.model_dump(mode="json")
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, (date, datetime, uuid.UUID)):
        return str(o)
    raise TypeError(type(o))


def dumps(o: Any) -> str:
    return json.dumps(o, default=_json)


@dataclass
class Tool:
    name: str
    description: str
    schema: dict
    fn: Callable[..., Any]

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.schema}


@dataclass
class RunRecord:
    run_id: uuid.UUID
    agent: str
    model: str
    prompt_version: str
    status: str = "OK"                    # OK | INVALID_OUTPUT | ERROR | LIMIT
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    cost_usd: float | None = None
    tool_calls: list[dict] = field(default_factory=list)
    refused_tools: list[str] = field(default_factory=list)


class AgentFailed(RuntimeError):
    def __init__(self, record: RunRecord, reason: str):
        super().__init__(reason)
        self.record, self.reason = record, reason


def run_agent(*, agent: str, provider: LLMProvider, settings: AgentSettings, llm_config: LLMConfig,
              system: str, prompt_version: str, user_message: str, tools: list[Tool],
              submit_name: str, submit_schema: dict, parse: Callable[[dict], BaseModel]) -> tuple[BaseModel, RunRecord]:
    with span("agent.run", {"agent": agent, "provider": getattr(provider, "name", "?"), "model": settings.model,
                            "prompt_version": prompt_version}) as sp:
        rec: RunRecord | None = None
        try:
            out, rec = _run_agent(agent=agent, provider=provider, settings=settings, llm_config=llm_config,
                                  system=system, prompt_version=prompt_version, user_message=user_message,
                                  tools=tools, submit_name=submit_name, submit_schema=submit_schema, parse=parse)
            return out, rec
        except AgentFailed as e:
            rec = e.record
            raise
        finally:
            if rec is not None:
                sp.set_attribute("status", rec.status)
                sp.set_attribute("tokens.input", rec.input_tokens)
                sp.set_attribute("tokens.output", rec.output_tokens)
                sp.set_attribute("tool_calls", len(rec.tool_calls))
                if rec.cost_usd is not None:
                    sp.set_attribute("cost_usd", rec.cost_usd)


def _run_agent(*, agent, provider, settings, llm_config, system, prompt_version, user_message, tools,
               submit_name, submit_schema, parse) -> tuple[BaseModel, RunRecord]:
    allowed = TOOL_ALLOWLIST[agent] | {submit_name}
    registry = {t.name: t for t in tools if t.name in allowed}
    specs = [t.spec() for t in registry.values()] + [
        {"name": submit_name, "description": "Submit your final answer. Call exactly once.", "input_schema": submit_schema}]
    rec = RunRecord(uuid.uuid4(), agent, settings.model, prompt_version)
    messages: list[dict] = [{"role": "user", "content": user_message}]
    reasks = 0
    t0 = time.monotonic()
    for _turn in range(RUN_LIMITS["max_llm_turns"]):
        if time.monotonic() - t0 > RUN_LIMITS["timeout_seconds"]:
            rec.status = "LIMIT"
            raise AgentFailed(rec, "timeout")
        with span("llm.call", {"agent": agent, "turn": _turn}) as sp:
            r = provider.complete(model=settings.model, system=system, messages=messages, tools=specs,
                                  max_tokens=settings.max_tokens, temperature=settings.temperature)
            sp.set_attribute("tokens.input", r.input_tokens)
            sp.set_attribute("tokens.output", r.output_tokens)
        rec.input_tokens += r.input_tokens
        rec.output_tokens += r.output_tokens
        rec.latency_ms += r.latency_ms
        rec.cost_usd = llm_config.cost(settings.model, rec.input_tokens, rec.output_tokens)
        if not r.tool_calls:
            messages += [{"role": "assistant", "content": r.raw_content or [{"type": "text", "text": r.text or "."}]},
                         {"role": "user", "content": f"Call `{submit_name}` to give your answer."}]
            continue
        messages.append({"role": "assistant", "content": r.raw_content})
        results = []
        final = None
        for call in r.tool_calls:
            if call.name == submit_name:
                try:
                    final = parse(call.input)
                except (ValidationError, ValueError, ArithmeticError, KeyError, TypeError) as e:
                    reasks += 1
                    if reasks > 1:
                        rec.status = "INVALID_OUTPUT"
                        raise AgentFailed(rec, f"invalid output after re-ask: {e}") from e
                    results.append({"type": "tool_result", "tool_use_id": call.id, "is_error": True,
                                    "content": f"Invalid answer, fix and resubmit: {e}"[:2000]})
                continue
            if call.name not in registry:
                rec.refused_tools.append(call.name)
                results.append({"type": "tool_result", "tool_use_id": call.id, "is_error": True,
                                "content": f"Tool '{call.name}' is not available to this agent."})
                continue
            if len(rec.tool_calls) >= RUN_LIMITS["max_tool_calls"]:
                results.append({"type": "tool_result", "tool_use_id": call.id, "is_error": True,
                                "content": "Tool call limit reached. Submit your answer now."})
                continue
            try:
                with span("tool.call", {"agent": agent, "tool": call.name}):
                    out = registry[call.name].fn(**call.input)
                payload = dumps(out)
                rec.tool_calls.append({"tool": call.name, "args": call.input, "ok": True})
            except Exception as e:  # tool errors go back to the model, never crash the run
                payload = f"Tool error: {e}"
                rec.tool_calls.append({"tool": call.name, "args": call.input, "ok": False, "error": str(e)})
            results.append({"type": "tool_result", "tool_use_id": call.id, "content": payload[:12000]})
        if final is not None:
            return final, rec
        messages.append({"role": "user", "content": results})
    rec.status = "LIMIT"
    raise AgentFailed(rec, "turn limit reached without an answer")
