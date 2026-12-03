"""A rate-limited scenario run: the wait is reported apart, and time to diagnosis without it.

The model is the real ChatOpenAI client on canned HTTP responses (no network): the provider
refuses the first request with 429 and a 50 ms retry-after-ms, then submits a diagnosis.
"""

import json

import httpx
import openai
import pytest
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from opspilot_agent.llm.http_timing import TimedTransport
from opspilot_evals.report import render_markdown
from opspilot_evals.runner import error_kind
from tests.evals.support import new_store, run

DIAGNOSIS = {
    "root_cause_service": "payments",
    "category": "latency",
    "summary": "Every charge in payments takes about 1.2 s longer, which slows checkout.",
    "evidence": [
        {"source": "metrics", "service": "payments", "detail": "latency_p95 1450 ms vs 210 ms"}
    ],
    "confidence": 0.8,
    "proposed_action": {
        "type": "escalate",
        "target_service": "payments",
        "rationale": "Nothing to roll back; the payments team has to find the slow dependency.",
    },
}


def provider(request: httpx.Request) -> httpx.Response:
    if request.headers["x-stainless-retry-count"] == "0":
        return httpx.Response(
            429, headers={"retry-after-ms": "50"}, json={"error": {"message": "TPM limit"}}
        )
    call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "submit_diagnosis", "arguments": json.dumps(DIAGNOSIS)},
    }
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 0,
            "model": "openai/gpt-oss-120b",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 2_400, "completion_tokens": 350, "total_tokens": 2_750},
        },
    )


def model_on(handler) -> ChatOpenAI:
    """Configured as build_model configures a Groq model, on canned responses."""
    return ChatOpenAI(
        model="openai/gpt-oss-120b",
        base_url="https://provider.test/openai/v1",
        api_key=SecretStr("test-key-not-real"),
        max_retries=6,
        timeout=90,
        http_async_client=httpx.AsyncClient(transport=TimedTransport(httpx.MockTransport(handler))),
    )


@pytest.mark.parametrize(
    ("status", "headers", "error", "kind"),
    [
        # A spent daily quota: Retry-After past two minutes, so the client does not wait.
        (429, {"retry-after": "3600"}, {"message": "tokens per day (TPD)"}, "rate_limit"),
        (401, {}, {"message": "Invalid API Key", "code": "invalid_api_key"}, "provider"),
        (404, {}, {"message": "model not found", "code": "model_not_found"}, "provider"),
        (400, {}, {"message": "Failed to call a function.", "code": "tool_use_failed"}, "model"),
        (400, {}, {"message": "'temperature' is invalid", "code": None}, "error"),
    ],
)
async def test_what_the_client_raises_is_classified_for_the_run(status, headers, error, kind):
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, json={"error": error})

    with pytest.raises(openai.APIStatusError) as raised:
        await model_on(refuse).ainvoke("hi")
    assert error_kind(raised.value) == kind


async def test_rate_limit_waits_are_kept_out_of_the_time_to_diagnosis(tmp_path):
    model = model_on(provider)
    store = new_store(tmp_path / "run", ids=["payments-latency-spike"])
    report = await run(store, model)

    [record] = store.records()
    timing, score = record["timing"], record["score"]
    assert record["error"] is None
    assert record["tokens"] == 2_750
    assert timing["model_requests"] == 2
    assert timing["rate_limited_requests"] == 1
    assert timing["rate_limit_wait_s"] >= 0.05  # the refused request and the 50 ms it asked for
    assert timing["backoff_before_diagnosis_s"] == timing["rate_limit_wait_s"]
    assert score["root_cause_correct"] is True
    assert score["rate_limit_wait_s"] == timing["rate_limit_wait_s"]
    assert score["model_time_s"] == timing["model_s"]
    wall, net = score["time_to_diagnosis_s"], score["net_time_to_diagnosis_s"]
    assert wall >= 0.05
    assert net == round(max(0.0, wall - timing["rate_limit_wait_s"]), 3)
    assert net < wall

    summary = report["summary"]
    assert summary["rate_limited_requests"] == 1
    assert summary["total_rate_limit_wait_s"] == timing["rate_limit_wait_s"]
    assert summary["median_net_time_to_diagnosis_s"] == net
    assert summary["median_time_to_diagnosis_s"] == wall
    markdown = render_markdown(report)
    assert "| Waiting on rate limits (429), mean per incident / total (s) |" in markdown
    assert "(1 request refused)" in markdown
