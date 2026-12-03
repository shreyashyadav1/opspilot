"""How the model client retries, and how that time is kept apart from model latency.

The model is the real ChatOpenAI client that build_model creates, with its HTTP transport
replaced by canned responses (httpx.MockTransport), so nothing goes over the network. The SDK's
back-off sleep is replaced by one that advances a fake clock, which makes every duration exact.
"""

import anyio
import httpx
import openai
import pytest
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from opspilot_agent.llm import build_model
from opspilot_agent.llm.http_timing import Attempt, RequestLog, TimedTransport, record_requests


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def completion(prompt_tokens: int = 1_200, completion_tokens: int = 300) -> dict:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": "openai/gpt-oss-120b",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


class Provider:
    """Answers each request with the next of `replies`: (status, headers, body), taking
    `latency` seconds of the fake clock for a 200 and a tenth of a second for anything else."""

    def __init__(self, clock: Clock, replies: list, latency: float = 1.5) -> None:
        self.clock, self.replies, self.latency = clock, list(replies), latency
        self.retry_counts: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.retry_counts.append(request.headers["x-stainless-retry-count"])
        status, headers, body = self.replies.pop(0)
        self.clock.now += self.latency if status == 200 else 0.1
        return httpx.Response(status, headers=headers, json=body)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.now += seconds

    # The OpenAI SDK waits between retries with anyio.sleep.
    monkeypatch.setattr(anyio, "sleep", sleep)
    clock.slept = slept
    return clock


def model_on(provider: Provider, clock: Clock) -> ChatOpenAI:
    """Configured as build_model configures a Groq model, on the canned provider."""
    return ChatOpenAI(
        model="openai/gpt-oss-120b",
        base_url="https://provider.test/openai/v1",
        api_key=SecretStr("test-key-not-real"),
        max_retries=6,
        timeout=90,
        http_async_client=httpx.AsyncClient(
            transport=TimedTransport(httpx.MockTransport(provider), clock=clock)
        ),
    )


RATE_LIMITED = (429, {"retry-after": "7"}, {"error": {"message": "Rate limit reached"}})


async def test_a_429_waits_its_retry_after_and_the_wait_is_not_model_time(clock):
    provider = Provider(clock, [RATE_LIMITED, RATE_LIMITED, (200, {}, completion())])
    with record_requests() as log:
        reply = await model_on(provider, clock).ainvoke("hi")

    assert reply.usage_metadata["input_tokens"] == 1_200
    assert clock.slept == [7.0, 7.0]  # Retry-After is honoured as sent
    assert provider.retry_counts == ["0", "1", "2"]
    assert log.summary() == {
        "model_requests": 3,
        "rate_limited_requests": 2,
        "model_s": 1.5,
        "rate_limit_wait_s": 14.2,  # two refused requests (0.1 s each) and two 7 s waits
        "retry_wait_s": 0.0,
    }


async def test_a_server_error_backs_off_exponentially_and_counts_apart(clock):
    unavailable = (503, {}, {"error": {"message": "Service Unavailable"}})
    provider = Provider(clock, [unavailable, (200, {}, completion())])
    with record_requests() as log:
        await model_on(provider, clock).ainvoke("hi")

    # No Retry-After: 0.5 s for the first retry, less up to 25% jitter.
    [waited] = clock.slept
    assert 0.375 <= waited <= 0.5
    summary = log.summary()
    assert summary["rate_limited_requests"] == 0
    assert summary["rate_limit_wait_s"] == 0.0
    assert summary["retry_wait_s"] == pytest.approx(0.1 + waited, abs=0.001)
    assert summary["model_s"] == 1.5


async def test_a_retry_after_over_two_minutes_is_not_retried(clock):
    # What a spent daily quota looks like: the SDK gives up at once instead of waiting.
    spent = (429, {"retry-after": "3600"}, {"error": {"message": "tokens per day (TPD)"}})
    provider = Provider(clock, [spent])
    with record_requests() as log, pytest.raises(openai.RateLimitError) as raised:
        await model_on(provider, clock).ainvoke("hi")

    assert clock.slept == []
    assert raised.value.status_code == 429
    assert log.summary()["rate_limited_requests"] == 1
    assert log.summary()["rate_limit_wait_s"] == 0.1


async def test_a_bad_request_is_not_retried(clock):
    body = {
        "error": {
            "message": "Failed to call a function. Please adjust your prompt.",
            "type": "invalid_request_error",
            "code": "tool_use_failed",
        }
    }
    provider = Provider(clock, [(400, {}, body)])
    with pytest.raises(openai.BadRequestError) as raised:
        await model_on(provider, clock).ainvoke("hi")
    assert raised.value.code == "tool_use_failed"
    assert len(provider.retry_counts) == 1


async def test_requests_outside_a_recording_are_not_kept(clock):
    provider = Provider(clock, [(200, {}, completion()), (200, {}, completion())])
    model = model_on(provider, clock)
    await model.ainvoke("hi")
    with record_requests() as log:
        await model.ainvoke("hi")
    assert log.summary()["model_requests"] == 1


def test_a_new_request_does_not_count_the_gap_since_the_last_one():
    log = RequestLog(
        [Attempt(0.0, 1.0, 0, 200), Attempt(5.0, 6.5, 0, 429), Attempt(10.0, 11.0, 1, 200)]
    )
    assert log.summary() == {
        "model_requests": 3,
        "rate_limited_requests": 1,
        "model_s": 2.0,
        "rate_limit_wait_s": 5.0,  # 1.5 s refused, then 3.5 s until its retry
        "retry_wait_s": 0.0,
    }


def test_build_model_times_requests_only_when_asked(monkeypatch):
    monkeypatch.setattr("opspilot_agent.llm.factory.load_dotenv", lambda: None)
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    assert build_model("groq:openai/gpt-oss-120b").http_async_client is None
    timed = build_model("groq:openai/gpt-oss-120b", time_requests=True)
    assert isinstance(timed.http_async_client._transport, TimedTransport)
    assert timed.http_async_client.event_hooks["request"] == []  # still no trace context

    monkeypatch.setenv("SWITCHYARD_API_KEY", "sy-test-not-real")
    gateway = build_model("switchyard:gpt-oss-120b", time_requests=True).http_async_client
    assert isinstance(gateway._transport, TimedTransport)
    assert len(gateway.event_hooks["request"]) == 1  # and the trace context still goes along
