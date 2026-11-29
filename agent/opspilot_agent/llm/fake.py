"""Deterministic chat models that implement the LangChain interface without an API.

- `ScriptedChatModel` replays a fixed list of responses. Tests use it to drive every branch of
  the graph.
- `PlaybookChatModel` follows a fixed triage runbook and applies simple rules to the tool
  results. It needs no key, is fully reproducible, and serves as the non-LLM baseline in the
  benchmark. Its logic is deliberately simple: health and deploys, then error rate and p95
  latency everywhere, then logs of the most downstream abnormal service. When orders' own
  database check fails, it also reads the database's lock and transaction metrics (if the
  tools offer them), so it can tell a pool that orders drained itself from queries stuck in
  postgres. It blames postgres only when orders cannot use it: orders' database check fails
  and, for an outage, orders' pool is empty with threads waiting (it cannot open a connection,
  as opposed to a pool whose connections are all taken). postgres' own health check alone is
  not enough: it may be aimed at the wrong address.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import PrivateAttr

from opspilot_agent.prompts import SUBMIT_TOOL, served_postgres_metrics

DOWNSTREAM_FIRST = ("payments", "orders", "storefront")
# Where to look for the root cause: the database sits below orders.
SUSPECT_ORDER = ("postgres", *DOWNSTREAM_FIRST)
DB_METRICS = ("pg_lock_waits", "pg_longest_transaction_s")
# A blocking session: someone waits for a lock, and a transaction has been open this long.
# Absolute, not relative to the window: a lock held longer than the window looks normal there.
BLOCKING_TRANSACTION_S = 60
_FIRING = re.compile(r"Firing for about (\d+) minutes")


def _log_window_minutes(messages: Sequence[BaseMessage]) -> int:
    """Search logs from shortly before the alert fired; older errors belong to other events."""
    for message in messages:
        text = message.content if isinstance(message, HumanMessage) else None
        if isinstance(text, str) and (match := _FIRING.search(text)):
            return int(match.group(1)) + 1
    return 15


def _estimate_tokens(value: Any) -> int:
    """Stable token estimate for fakes (about four characters per token)."""
    return max(1, len(json.dumps(value, default=str)) // 4)


def _with_usage(message: AIMessage, messages: Sequence[BaseMessage]) -> AIMessage:
    if message.usage_metadata:
        return message
    prompt = [m.content for m in messages]
    input_tokens = _estimate_tokens(prompt)
    output_tokens = _estimate_tokens([message.content, message.tool_calls])
    return message.model_copy(
        update={
            "usage_metadata": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
            }
        }
    )


class _FakeBase(BaseChatModel):
    def bind_tools(self, tools: Sequence[Any], *, tool_choice: Any = None, **kwargs: Any) -> Any:
        formatted = [convert_to_openai_tool(tool) for tool in tools]
        return self.bind(tools=formatted, tool_choice=tool_choice, **kwargs)


class ScriptedChatModel(_FakeBase):
    """Replays `responses` in order and records what it was called with."""

    responses: list[AIMessage]
    _index: int = PrivateAttr(default=0)
    _calls: list[dict[str, Any]] = PrivateAttr(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    @property
    def calls(self) -> list[dict[str, Any]]:
        return self._calls

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        tools = [t["function"]["name"] for t in kwargs.get("tools") or []]
        self._calls.append(
            {"messages": list(messages), "tools": tools, "tool_choice": kwargs.get("tool_choice")}
        )
        if self._index >= len(self.responses):
            raise IndexError("ScriptedChatModel ran out of responses")
        message = self.responses[self._index]
        self._index += 1
        return ChatResult(generations=[ChatGeneration(message=_with_usage(message, messages))])


def _observations(messages: Sequence[BaseMessage]) -> list[tuple[str, dict[str, Any], Any]]:
    """(tool name, args, parsed JSON payload or None) for every answered tool call."""
    requested: dict[str, tuple[str, dict[str, Any]]] = {}
    observed = []
    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls:
                requested[call["id"]] = (call["name"], call["args"])
        elif isinstance(message, ToolMessage) and message.tool_call_id in requested:
            name, args = requested[message.tool_call_id]
            payload = None
            if message.status != "error" and isinstance(message.content, str):
                try:
                    payload = json.loads(message.content)
                except json.JSONDecodeError:
                    payload = None
            observed.append((name, args, payload))
    return observed


class _Findings:
    """What the playbook has learned so far, indexed for its rules."""

    def __init__(self, observations: list[tuple[str, dict[str, Any], Any]]) -> None:
        self.health: dict[str, dict[str, Any]] = {}
        self.metrics: dict[tuple[str, str], dict[str, Any]] = {}
        self.logs: dict[str, dict[str, Any]] = {}
        self.deploys: list[dict[str, Any]] = []
        for name, args, payload in observations:
            if payload is None:
                continue
            if name == "get_service_health":
                self.health.update({s["service"]: s for s in payload["services"]})
            elif name == "query_metric" and payload.get("series"):
                self.metrics[(args["service"], args["metric"])] = payload["series"][0]
            elif name == "search_logs":
                self.logs[args["service"]] = payload
            elif name == "get_recent_deploys":
                self.deploys = payload["deploys"]

    def metric(self, service: str, metric: str) -> dict[str, Any]:
        return self.metrics.get((service, metric), {})

    # Compared against the window minimum: the quietest recent value is the best available
    # picture of normal, even when earlier incidents are still visible in the window.
    def errors_up(self, service: str) -> bool:
        m = self.metric(service, "error_rate")
        latest, normal = m.get("latest"), m.get("min") or 0.0
        return latest is not None and latest > max(0.05, 3 * normal)

    def slower(self, service: str) -> bool:
        m = self.metric(service, "latency_p95")
        latest, normal = m.get("latest"), m.get("min")
        return latest is not None and normal is not None and latest > max(2 * normal, normal + 200)

    def unhealthy(self, service: str) -> bool:
        return self.health.get(service, {}).get("status", "healthy") != "healthy"

    def lock_contention(self) -> bool:
        waits = self.metric("postgres", "pg_lock_waits").get("latest")
        oldest = self.metric("postgres", "pg_longest_transaction_s").get("latest")
        return (waits or 0) >= 1 and (oldest or 0) >= BLOCKING_TRANSACTION_S

    def db_suspected(self) -> bool:
        """orders' own database check fails: the database may be the cause."""
        return "db" in self.health.get("orders", {}).get("failing_components", [])

    def cannot_connect(self) -> bool:
        """orders' pool is empty while threads wait: it cannot open a single connection."""
        active = self.metric("orders", "db_pool_active").get("latest")
        pending = self.metric("orders", "db_pool_pending").get("latest")
        return active == 0 and (pending or 0) > 0

    def db_down(self) -> bool:
        return self.unhealthy("postgres") and self.cannot_connect()

    def abnormal(self, service: str) -> bool:
        if service == "postgres":
            # Only a database that orders cannot use explains orders' failures.
            return self.db_suspected() and (self.db_down() or self.lock_contention())
        return self.unhealthy(service) or self.errors_up(service) or self.slower(service)

    def suspect(self) -> str:
        return next((s for s in SUSPECT_ORDER if self.abnormal(s)), "storefront")

    def log_text(self, service: str) -> str:
        logs = self.logs.get(service, {})
        messages = [m["example"] for m in logs.get("top_messages", [])]
        messages += [f"{r['message']} {r.get('error_type', '')}" for r in logs.get("recent", [])]
        return " ".join(messages)

    def config_deploys(self, service: str) -> list[dict[str, Any]]:
        return [
            d
            for d in self.deploys
            if d["service"] == service and d["kind"] == "deploy" and d.get("config_diff")
        ]


def _metric_evidence(findings: _Findings, service: str) -> list[dict[str, Any]]:
    evidence = []
    for metric, unit in (("error_rate", ""), ("latency_p95", " ms")):
        m = findings.metric(service, metric)
        if m.get("latest") is not None:
            baseline = (
                f"vs baseline {m['baseline']}{unit}"
                if m.get("baseline") is not None
                else "with no baseline in the window yet"
            )
            evidence.append(
                {
                    "source": "metrics",
                    "service": service,
                    "detail": f"{metric} {m['latest']}{unit} {baseline} ({m['trend']})",
                }
            )
    return evidence


def _db_metric_evidence(findings: _Findings) -> list[dict[str, Any]]:
    evidence = []
    for metric, unit in (("pg_lock_waits", " sessions"), ("pg_longest_transaction_s", " s")):
        m = findings.metric("postgres", metric)
        if m.get("latest") is not None:
            evidence.append(
                {
                    "source": "metrics",
                    "service": "postgres",
                    "detail": f"{metric} {m['latest']}{unit} vs baseline {m['baseline']}{unit} "
                    f"({m['trend']})",
                }
            )
    return evidence


def _postgres_diagnosis(findings: _Findings) -> dict[str, Any]:
    """The database is the most downstream abnormal component. Nothing can act on it."""
    health = findings.health.get("postgres", {})
    # Lock evidence outranks the health check, which may be aimed at the wrong address.
    down = not findings.lock_contention()
    category = "dependency_outage" if down else "latency"
    evidence: list[dict[str, Any]] = []
    if down:
        pending = findings.metric("orders", "db_pool_pending").get("latest")
        evidence += [
            {
                "source": "health",
                "service": "postgres",
                "detail": f"{health.get('status')}: {health.get('detail') or 'no detail'}"[:400],
            },
            {
                "source": "metrics",
                "service": "orders",
                "detail": f"db_pool_active 0 with {pending} threads waiting: orders cannot open "
                "a connection",
            },
        ]
    evidence += _db_metric_evidence(findings)
    orders = findings.health.get("orders", {})
    if findings.unhealthy("orders"):
        evidence.append(
            {
                "source": "health",
                "service": "orders",
                "detail": f"{orders.get('status')} (HTTP {orders.get('http_status')}): "
                f"{orders.get('detail') or 'no detail'}"[:400],
            }
        )
    top = findings.logs.get("orders", {}).get("top_messages", [])
    if top:
        evidence.append(
            {
                "source": "logs",
                "service": "orders",
                "detail": f"{top[0]['count']}x {top[0]['level']}: {top[0]['example']}"[:400],
            }
        )
    what = (
        "postgres does not answer, so orders cannot open connections"
        if down
        else "statements in postgres wait on a lock that another session holds"
    )
    return {
        "root_cause_service": "postgres",
        "category": category,
        "summary": f"{what}; orders and storefront fail only because of it.",
        "evidence": evidence[:8],
        "confidence": 0.8,
        "proposed_action": {
            "type": "escalate",
            "target_service": "postgres",
            "rationale": "No tool can act on the database: page the team that owns postgres to "
            + ("restore it." if down else "end the blocking session."),
        },
    }


def playbook_diagnosis(findings: _Findings) -> dict[str, Any]:
    suspect = findings.suspect()
    if suspect == "postgres":
        return _postgres_diagnosis(findings)
    health = findings.health.get(suspect, {})
    text = findings.log_text(suspect).lower()
    pending = (
        findings.metric("orders", "db_pool_pending").get("latest") if suspect == "orders" else 0
    )
    deploys = findings.config_deploys(suspect)
    down = health.get("detail") == "service_unavailable" or health.get("status") == "unreachable"

    exhausted = "connection is not available" in text or "memoryerror" in text
    if exhausted or (pending or 0) > 0:
        category, action = "resource_exhaustion", "restart_service"
    elif down:
        category, action = "dependency_outage", "escalate"
    elif deploys:
        category, action = "bad_deploy", "rollback_deploy"
    elif findings.errors_up(suspect):
        category, action = "error_rate", "escalate"
    elif findings.slower(suspect):
        category, action = "latency", "escalate"
    else:
        category, action = "error_rate", "escalate"

    evidence: list[dict[str, Any]] = []
    if findings.unhealthy(suspect):
        evidence.append(
            {
                "source": "health",
                "service": suspect,
                "detail": f"{health.get('status')} (HTTP {health.get('http_status')}): "
                f"{health.get('detail') or 'no detail'}"[:400],
            }
        )
    evidence += _metric_evidence(findings, suspect)
    top = findings.logs.get(suspect, {}).get("top_messages", [])
    if top:
        evidence.append(
            {
                "source": "logs",
                "service": suspect,
                "detail": f"{top[0]['count']}x {top[0]['level']}: {top[0]['example']}"[:400],
            }
        )
    if suspect == "orders" and findings.metric("postgres", "pg_lock_waits"):
        # The database was checked and is not what blocks orders.
        evidence += _db_metric_evidence(findings)[:1]
    if category == "bad_deploy":
        deploy = deploys[0]
        evidence.append(
            {
                "source": "deploys",
                "service": suspect,
                "detail": f"{deploy['version']} deployed at {deploy['deployed_at']}: "
                f"{json.dumps(deploy['config_diff'])}"[:400],
            }
        )
    if not evidence:
        evidence.append(
            {"source": "health", "service": suspect, "detail": "no clear anomaly found"}
        )

    confident = findings.abnormal(suspect)
    return {
        "root_cause_service": suspect,
        "category": category,
        "summary": f"{suspect} is the most downstream service behaving abnormally; "
        f"signals point to {category.replace('_', ' ')}.",
        "evidence": evidence[:8],
        "confidence": 0.8 if confident else 0.3,
        "proposed_action": {
            "type": action,
            "target_service": suspect,
            "rationale": f"Runbook action for {category.replace('_', ' ')} in {suspect}.",
        },
    }


class PlaybookChatModel(_FakeBase):
    """A fixed four-turn triage runbook driven by tool results."""

    model_name: str = "playbook"

    @property
    def _llm_type(self) -> str:
        return "playbook"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        turn = sum(isinstance(m, AIMessage) for m in messages)
        findings = _Findings(_observations(messages))
        db_metrics = set(DB_METRICS) <= set(served_postgres_metrics(kwargs.get("tools") or []))
        if turn == 0:
            calls = [
                ("get_service_health", {}),
                ("get_recent_deploys", {"since_minutes": 60}),
            ]
        elif turn == 1:
            calls = [
                ("query_metric", {"service": s, "metric": m})
                for s in DOWNSTREAM_FIRST
                for m in ("error_rate", "latency_p95")
            ]
        elif turn == 2:
            suspect = findings.suspect()
            window = _log_window_minutes(messages)
            # postgres has no logs of its own: its errors are in orders' logs.
            logs_of = "orders" if suspect == "postgres" else suspect
            calls = [
                ("search_logs", {"service": logs_of, "level": "WARN", "since_minutes": window})
            ]
            if logs_of == "orders":
                calls.append(("query_metric", {"service": "orders", "metric": "db_pool_pending"}))
                if findings.db_suspected():
                    calls.append(
                        ("query_metric", {"service": "orders", "metric": "db_pool_active"})
                    )
                    if db_metrics:
                        calls += [
                            ("query_metric", {"service": "postgres", "metric": m})
                            for m in DB_METRICS
                        ]
        else:
            calls = [(SUBMIT_TOOL, playbook_diagnosis(findings))]
        message = AIMessage(
            content="",
            tool_calls=[
                {"name": name, "args": args, "id": f"call_{turn}_{i}", "type": "tool_call"}
                for i, (name, args) in enumerate(calls)
            ],
            # Not estimated like ScriptedChatModel's test double: this is the baseline actually
            # reported by the API and the benchmark, and it makes no model calls, so the honest
            # number is zero, not a guess dressed up as a token count.
            usage_metadata={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])
