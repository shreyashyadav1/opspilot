"""Time a model's HTTP requests, so waiting on rate limits is not counted as model latency.

Every OpenAI-compatible provider here (Groq included) goes through the OpenAI SDK, which retries
a request by itself inside one model call. `build_model` sets `max_retries=6`; openai 3.x then
retries 408, 409, 429 and 5xx responses, timeouts and connection errors. Before a retry it waits
what the server's `retry-after-ms` or `Retry-After` header asks for, when that is at most two
minutes, and does not retry at all when it asks for longer (a spent daily quota, typically).
Without the header it backs off exponentially: 0.5 s doubling up to 8 s, less up to 25% jitter.
None of that is visible to the caller, so a model turn's wall time includes the back-off.

`TimedTransport` wraps the HTTP transport and records each attempt; the SDK numbers its attempts
in the `x-stainless-retry-count` header, so an attempt with a higher count than the one before it
is that request's retry. `RequestLog.summary()` then splits the time into:

- `model_s`: attempts the provider answered (the model's own latency, network included);
- `rate_limit_wait_s`: attempts refused with 429, plus the wait until their retry was sent;
- `retry_wait_s`: the same for other retried failures (5xx, 408, 409, timeouts, broken
  connections).

Attempts are only recorded inside `record_requests()`, which keeps one log per asyncio context;
everywhere else the transport just passes requests through.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import httpx


def _failed(status: int | None) -> bool:
    """A failure the SDK retries, other than a rate limit."""
    return status is None or status in (408, 409) or status >= 500


@dataclass(frozen=True)
class Attempt:
    started: float
    ended: float
    retry_count: int
    status: int | None  # None: no response (timeout, connection error, cancelled)


@dataclass
class RequestLog:
    attempts: list[Attempt] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        model_s = rate_limit_s = retry_s = 0.0
        rate_limited = 0
        for index, attempt in enumerate(self.attempts):
            spent = attempt.ended - attempt.started
            following = self.attempts[index + 1] if index + 1 < len(self.attempts) else None
            if following is not None and following.retry_count > attempt.retry_count:
                # The SDK slept between this attempt and its retry.
                spent += max(0.0, following.started - attempt.ended)
            if attempt.status == 429:
                rate_limited += 1
                rate_limit_s += spent
            elif _failed(attempt.status):
                retry_s += spent
            else:
                model_s += spent
        return {
            "model_requests": len(self.attempts),
            "rate_limited_requests": rate_limited,
            "model_s": round(model_s, 3),
            "rate_limit_wait_s": round(rate_limit_s, 3),
            "retry_wait_s": round(retry_s, 3),
        }


_active: ContextVar[RequestLog | None] = ContextVar("opspilot_request_log", default=None)


@contextmanager
def record_requests() -> Iterator[RequestLog]:
    """Record the model requests made in this context (and the tasks it starts) into a log."""
    log = RequestLog()
    token = _active.set(log)
    try:
        yield log
    finally:
        _active.reset(token)


def _retry_count(request: httpx.Request) -> int:
    try:
        return int(request.headers.get("x-stainless-retry-count", "0"))
    except ValueError:
        return 0


class TimedTransport(httpx.AsyncBaseTransport):
    """An async transport that records every attempt into the active `RequestLog`."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.inner = inner or httpx.AsyncHTTPTransport()
        self._clock = clock

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        log = _active.get()
        if log is None:
            return await self.inner.handle_async_request(request)
        started, retry_count = self._clock(), _retry_count(request)
        try:
            response = await self.inner.handle_async_request(request)
        except BaseException:
            log.attempts.append(Attempt(started, self._clock(), retry_count, None))
            raise
        log.attempts.append(Attempt(started, self._clock(), retry_count, response.status_code))
        return response

    async def aclose(self) -> None:
        await self.inner.aclose()


def timed_http_client(
    inner: httpx.AsyncBaseTransport | None = None, **kwargs: Any
) -> httpx.AsyncClient:
    """An async client for the OpenAI SDK whose requests `record_requests()` can see."""
    return httpx.AsyncClient(transport=TimedTransport(inner), **kwargs)
