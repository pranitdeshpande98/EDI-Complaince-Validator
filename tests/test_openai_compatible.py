"""OpenAI-compatible provider (Groq, Ollama): message translation and a full agent run on a fake client."""
import json
import uuid
from types import SimpleNamespace as NS

import pytest

from edi_price.agents.baseline import root_cause_script
from edi_price.llm.provider import (
    LLMConfig,
    LLMUnavailable,
    OpenAICompatibleProvider,
    make_provider,
    to_openai_messages,
    to_openai_tools,
)


def test_message_translation():
    msgs = [{"role": "user", "content": "case"},
            {"role": "assistant", "content": [{"type": "text", "text": "looking"},
                                              {"type": "tool_use", "id": "c1", "name": "find_deals", "input": {"material": "1"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "[]"},
                                         {"type": "tool_result", "tool_use_id": "c2", "content": "nope", "is_error": True}]}]
    out = to_openai_messages("sys", msgs)
    assert out[0] == {"role": "system", "content": "sys"}
    assert out[2]["tool_calls"][0]["function"] == {"name": "find_deals", "arguments": json.dumps({"material": "1"})}
    assert out[3] == {"role": "tool", "tool_call_id": "c1", "content": "[]"}
    assert out[4]["content"].startswith("ERROR: ")
    assert to_openai_tools([{"name": "t", "description": "d", "input_schema": {"type": "object"}}])[0]["function"]["parameters"] == {"type": "object"}


def test_openai_is_the_default_and_uses_reasoning_model_settings(monkeypatch):
    cfg = LLMConfig()
    assert cfg.provider == "openai" and {a.model for a in cfg.agents.values()} == {"gpt-6.1-terra"}
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    p = make_provider(cfg)
    assert p.token_param == "max_completion_tokens" and not p.send_temperature and p.min_output_tokens == 4000
    assert p.reasoning_effort == "none"


def test_reasoning_settings_reach_the_request():
    sent = {}

    class C:
        completions = None

        def create(self, **kw):
            sent.update(kw)
            return NS(model=kw["model"], usage=NS(prompt_tokens=1, completion_tokens=1),
                      choices=[NS(finish_reason="stop", message=NS(content="hi", tool_calls=None))])
    c = C()
    c.completions = c
    p = object.__new__(OpenAICompatibleProvider)
    p.name, p._client = "openai", NS(chat=c)
    p.token_param, p.send_temperature, p.min_output_tokens = "max_completion_tokens", False, 8000
    p.reasoning_effort = "none"
    p.complete(model="gpt-6.1-terra", system="s", messages=[{"role": "user", "content": "x"}], tools=[],
               max_tokens=2000, temperature=0.0)
    assert sent["max_completion_tokens"] == 8000 and "temperature" not in sent and "max_tokens" not in sent
    assert sent["reasoning_effort"] == "none"


def test_groq_config_uses_one_model_and_needs_a_key(monkeypatch):
    cfg = LLMConfig(provider="groq")
    assert {a.model for a in cfg.agents.values()} == {"openai/gpt-oss-120b"}
    assert cfg.cost("openai/gpt-oss-120b", 1_000_000, 1_000_000) == 0.75
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(LLMUnavailable):
        make_provider(cfg)


class FakeChat:
    """Plays the baseline script through the OpenAI wire format."""

    def __init__(self):
        self.completions = self

    def create(self, *, model, messages, tools, max_tokens, temperature):
        names = {t["function"]["name"] for t in tools or []}
        if "submit_verdict" in names:
            calls = [NS(id="j1", function=NS(name="submit_verdict", arguments=json.dumps(
                {"verdict": "PASS", "rubric": {"clear": 4, "correct": 4, "actionable": 4}})))]
        else:
            anth = [{"role": "user", "content": messages[1]["content"]}]
            results = [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                       for m in messages if m["role"] == "tool"]
            if results:
                anth.append({"role": "user", "content": results})
            r = root_cause_script(messages[0]["content"], anth, [])
            c = r.tool_calls[0]
            calls = [NS(id=c.id, function=NS(name=c.name, arguments=json.dumps(c.input)))]
        return NS(model=model, usage=NS(prompt_tokens=1000, completion_tokens=200),
                  choices=[NS(finish_reason="tool_calls", message=NS(content=None, tool_calls=calls))])


def test_full_case_runs_through_the_openai_wire_format(dataset):
    from edi_price.agents.workflow import Deps, start
    from edi_price.evals.agent_eval import Harness
    from tests.test_agents import _case
    h = Harness(dataset[0])
    case = _case(h, want_high=False, category="MISSING_TARIFF")
    p = object.__new__(OpenAICompatibleProvider)
    p.name, p._client = "groq", NS(chat=FakeChat())
    p.token_param, p.send_temperature, p.min_output_tokens = "max_tokens", True, 0
    cfg = LLMConfig(provider="groq")
    _, _, out = start(Deps(case, h.index, h.pipe.store, p, cfg, uuid.uuid4()))
    assert out["status"] == "READY_FOR_REVIEW"
    assert out["runs"][0]["model"] == "openai/gpt-oss-120b" and out["runs"][0]["cost_usd"] > 0


def test_dotenv_is_read_without_overriding(tmp_path, monkeypatch):
    import os

    from edi_price.llm.provider import load_dotenv
    (tmp_path / ".env").write_text('OPENAI_API_KEY="sk-from-file"\nLLM_PROVIDER=openai   # comment\nEMPTY=\n')
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    load_dotenv(tmp_path / ".env")
    assert os.environ["OPENAI_API_KEY"] == "sk-from-file" and os.environ["LLM_PROVIDER"] == "groq"
    assert "EMPTY" not in os.environ
