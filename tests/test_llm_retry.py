import pytest
from langchain_core.exceptions import OutputParserException

from core.llm import groq_retry


def test_malformed_model_output_is_retried():
    calls = []

    @groq_retry
    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise OutputParserException("bad json")
        return "ok"

    flaky.retry.sleep = lambda _: None  # skip the real backoff
    assert flaky() == "ok"
    assert len(calls) == 3


def test_list_wrapped_object_is_unwrapped(monkeypatch):
    import json

    from pydantic import BaseModel

    from core import llm

    class Out(BaseModel):
        a: int

    class FakeLLM:
        def with_structured_output(self, *a, **k):
            return self

        def invoke(self, prompt, config=None):
            raw = type("M", (), {"content": json.dumps([{"a": 1}])})()
            return {"raw": raw, "parsed": None, "parsing_error": "list"}

    monkeypatch.setattr(llm, "get_llm", lambda model=None: FakeLLM())
    assert llm.invoke_structured(Out, "p", "ask") == Out(a=1)


class _FakeLLM:
    """Records which model each call went to; raises the queued errors first."""

    def __init__(self, calls, errors):
        self.calls, self.errors = calls, errors

    def with_structured_output(self, *a, **k):
        return self

    def invoke(self, prompt, config=None):
        if self.errors:
            raise self.errors.pop(0)
        raw = type("M", (), {"content": "{}", "usage_metadata": {"input_tokens": 1, "output_tokens": 1}})()
        return {"raw": raw, "parsed": "ok", "parsing_error": None}


def _rate_limit():
    import httpx
    from groq import RateLimitError

    req = httpx.Request("POST", "https://api.groq.com")
    return RateLimitError("429", response=httpx.Response(429, request=req), body=None)


def _patch(monkeypatch, errors):
    from core import llm

    calls = []

    def fake_get_llm(model=llm.MODEL_NAME):
        calls.append(model)
        return _FakeLLM(calls, errors)

    monkeypatch.setattr(llm, "get_llm", fake_get_llm)
    return llm, calls


def test_each_task_uses_its_primary_model(monkeypatch):
    llm, calls = _patch(monkeypatch, [])
    for task, (primary, _) in llm.ROUTES.items():
        calls.clear()
        assert llm.invoke_structured(object, "p", task) == "ok"
        assert calls == [primary]
        assert llm.last_model.get() == primary


def test_rate_limit_switches_to_fallback(monkeypatch):
    llm, calls = _patch(monkeypatch, [_rate_limit()])
    primary, fallback = llm.ROUTES["ask"]
    assert llm.invoke_structured(object, "p", "ask") == "ok"
    assert calls == [primary, fallback]
    assert llm.last_model.get() == fallback


def test_both_models_rate_limited_raises_for_backoff(monkeypatch):
    from groq import RateLimitError

    llm, calls = _patch(monkeypatch, [_rate_limit(), _rate_limit()])
    with pytest.raises(RateLimitError):
        llm.invoke_structured(object, "p", "explain")
    assert calls == list(llm.ROUTES["explain"])
