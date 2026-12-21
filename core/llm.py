"""Groq LLM client with retry/backoff for free-tier rate limits.

Free-tier Groq accounts hit 429s under normal load, not just abuse - the
retry policy below is a normal part of operating within that tier, not a
fallback for exceptional failures.
"""

from __future__ import annotations

import json
import logging
import time
from contextvars import ContextVar
from functools import lru_cache

from groq import APIConnectionError, APITimeoutError, InternalServerError, RateLimitError
from langchain_core.exceptions import OutputParserException
from langchain_groq import ChatGroq
from pydantic import BaseModel, ValidationError
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from config import get_settings

logger = logging.getLogger(__name__)

# llama-3.3-70b-versatile (the brief's pick) was removed from Groq's catalog (404 model_not_found);
# openai/gpt-oss-120b replaces it and supports .with_structured_output(). If this 404s again,
# re-check `Groq().models.list()`.
MODEL_NAME = "openai/gpt-oss-120b"
SMALL_MODEL = "openai/gpt-oss-20b"

# task -> (primary, fallback). Free-tier rate limits are per model, so a 429 on one
# model can be served by the other right away. Placement measured in evals/results/routing_report.md:
# ask held correctness on 20b; explain misquoted more on 20b; strategy has no eval, so it stays on 120b.
ROUTES: dict[str, tuple[str, str]] = {
    "ask": (SMALL_MODEL, MODEL_NAME),
    "strategy": (MODEL_NAME, SMALL_MODEL),
    "explain": (MODEL_NAME, SMALL_MODEL),
}

# Model that served the last invoke_structured call in this context (read by routes that cache it).
last_model: ContextVar[str] = ContextVar("last_model", default=MODEL_NAME)

# OutputParserException: gpt-oss occasionally emits malformed JSON for structured output; a resample fixes it.
RETRYABLE_ERRORS = (
    RateLimitError,
    APIConnectionError,
    APITimeoutError,
    InternalServerError,
    OutputParserException,
)


@lru_cache
def get_llm(model: str = MODEL_NAME) -> ChatGroq:
    settings = get_settings()
    # gpt-oss spends completion tokens on reasoning before the JSON; Groq's default cap
    # sometimes runs out first (400 json_validate_failed), so set it explicitly.
    return ChatGroq(api_key=settings.groq_api_key, model=model, temperature=0.2, max_tokens=16384)


def _call(schema: type[BaseModel], prompt: str, task: str, model: str, fallback: bool) -> dict:
    start = time.monotonic()
    meta = {"task": task, "model": model, "fallback": fallback}
    # LangChain run metadata lands on the MLflow trace when autolog is on; a no-op otherwise.
    result = (
        get_llm(model)
        .with_structured_output(schema, method="json_schema", include_raw=True)
        .invoke(prompt, config={"metadata": meta, "tags": [f"task:{task}"]})
    )
    usage = getattr(result["raw"], "usage_metadata", None) or {}
    logger.info(
        "llm task=%s model=%s fallback=%s in=%s out=%s latency_ms=%d",
        task, model, fallback, usage.get("input_tokens"), usage.get("output_tokens"),
        (time.monotonic() - start) * 1000,
    )
    last_model.set(model)
    return result


def invoke_structured(schema: type[BaseModel], prompt: str, task: str):
    """Structured output via json_schema (gpt-oss often ignores tool calling), routed by task.

    A 429 on the primary goes straight to the fallback model; if that also 429s
    the error propagates and groq_retry backs off.

    gpt-oss sometimes wraps the object in a one-element list; unwrap that
    instead of failing. Anything else unparseable still raises
    OutputParserException, which groq_retry resamples.
    """
    primary, fallback = ROUTES[task]
    try:
        result = _call(schema, prompt, task, primary, fallback=False)
    except RateLimitError:
        logger.warning("Rate limited on %s for %s; falling back to %s", primary, task, fallback)
        result = _call(schema, prompt, task, fallback, fallback=True)
    if result["parsed"] is not None:
        return result["parsed"]
    try:
        data = json.loads(result["raw"].content)
        if isinstance(data, list) and len(data) == 1:
            return schema.model_validate(data[0])
    except (ValueError, ValidationError):
        pass
    raise OutputParserException(f"Could not parse {schema.__name__}: {result['parsing_error']}")


def _log_retry(retry_state) -> None:
    exc = retry_state.outcome.exception()
    logger.warning(
        "Groq call failed (attempt %d), retrying: %s: %s",
        retry_state.attempt_number,
        type(exc).__name__,
        exc,
    )


groq_retry = retry(
    retry=retry_if_exception_type(RETRYABLE_ERRORS),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    stop=stop_after_attempt(5),
    before_sleep=_log_retry,
    reraise=True,
)
