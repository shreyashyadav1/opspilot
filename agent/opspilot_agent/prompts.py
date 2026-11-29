"""Prompts for the investigation loop."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from opspilot_mcp.catalog import dependency_summary
from opspilot_mcp.metrics import defined_for

SUBMIT_TOOL = "submit_diagnosis"

SYSTEM_PROMPT = """\
You are OpsPilot, an on-call SRE agent. An alert fired in a small e-commerce system. Find the \
root cause with the read-only tools, then call {submit} exactly once.

System (request path: storefront -> orders -> postgres and payments):
{catalog}

How to investigate:
1. Start broad: get_service_health (no arguments) and get_recent_deploys.
2. Compare metrics with their baseline using query_metric: error_rate, latency_p95, \
upstream_error_rate, request_rate, memory_used_mb, and db_pool_active / db_pool_pending for \
orders. {postgres_metrics}
3. Read the errors of services that look wrong with search_logs (level WARN or ERROR). \
Follow a trace_id across services when that helps. postgres has no logs of its own here: its \
errors show up in orders' logs.
4. The alerting service is often only where symptoms show. The root cause is usually the most \
downstream service whose own behaviour is abnormal; a service that fails only because a \
dependency fails is not the root cause. When orders reports database errors, check postgres \
itself before blaming either: orders' own pool can run dry while postgres is fine, and a \
postgres problem can look like a pool problem in orders.
5. A recent deploy is the cause only if its change explains the errors in both timing and \
content. A deploy that changes nothing relevant is a coincidence.
6. Be efficient: never repeat an identical call. You have at most {max_turns} turns.

Categories:
- latency: the service itself became slow; errors are not the main symptom.
- error_rate: the service throws errors from its own code, with no related deploy.
- resource_exhaustion: the service ran out of a resource, such as database connections or \
memory.
- bad_deploy: a recent deploy or config change to that service broke it.
- dependency_outage: the service is down: failing health checks, no fresh metrics or logs.
For postgres, latency covers queries stuck behind another session's lock, and \
dependency_outage a server that does not answer. postgres has no deploys, so bad_deploy never \
applies to it.

Proposed actions:
- rollback_deploy: revert the root-cause service's latest deploy (bad_deploy only; not for \
postgres). A human must approve it; you cannot run it yourself.
- restart_service: for resource exhaustion such as leaked connections or leaked memory.
- escalate: page the owning team (latency, error_rate, dependency_outage, and any postgres \
problem: you have no tool that can act on the database).
- none: nothing to do.

Cite concrete tool results (numbers, log lines, versions) as evidence."""

NUDGE = (
    "Continue the investigation with the tools, or call {submit} if you have enough evidence. "
    "Reply with tool calls only."
)


def system_prompt(max_turns: int, postgres_metrics: Sequence[str] = ()) -> str:
    """`postgres_metrics`: what query_metric offers for postgres (see served_postgres_metrics)."""
    metrics = (
        f"For postgres: {', '.join(postgres_metrics)}."
        if postgres_metrics
        else "No metrics are collected for postgres here: check it with get_service_health."
    )
    return SYSTEM_PROMPT.format(
        submit=SUBMIT_TOOL,
        catalog=dependency_summary(),
        max_turns=max_turns,
        postgres_metrics=metrics,
    )


def _parameters(tool: Any) -> dict[str, Any]:
    """A tool's JSON-schema parameters, from a LangChain tool or an OpenAI-format tool dict."""
    if isinstance(tool, dict):
        return tool.get("function", {}).get("parameters") or {}
    schema = getattr(tool, "args_schema", None)
    if isinstance(schema, dict):
        return schema
    return schema.model_json_schema() if schema is not None else {}


def _name(tool: Any) -> str | None:
    return tool.get("function", {}).get("name") if isinstance(tool, dict) else tool.name


def served_postgres_metrics(tools: Sequence[Any]) -> tuple[str, ...]:
    """The metrics query_metric offers for postgres, read from the tool's own schema.

    The MCP server builds query_metric's choices from what its backend can serve, so this is
    empty against a stack that collects no Postgres metrics (the live one today), and the
    prompt and the playbook then do not ask for them.
    """
    tool = next((t for t in tools if _name(t) == "query_metric"), None)
    properties = _parameters(tool).get("properties", {}) if tool is not None else {}
    if "postgres" not in properties.get("service", {}).get("enum", []):
        return ()
    offered = properties.get("metric", {}).get("enum", [])
    return tuple(m for m in defined_for("postgres") if m in offered)


def nudge() -> str:
    return NUDGE.format(submit=SUBMIT_TOOL)


def alert_message(
    title: str,
    service: str | None,
    details: str | None = None,
    started_minutes_ago: float | None = None,
) -> str:
    """The first user message of an investigation. `service` is where the alert fired, if known."""
    lines = [f"ALERT: {title}"]
    if service:
        lines.append(f"Service: {service}")
    lines.append(f"Details: {details or title}")
    if started_minutes_ago is not None:
        lines.append(f"Firing for about {max(1, round(started_minutes_ago))} minutes.")
    lines.append("Investigate the root cause and submit a diagnosis.")
    return "\n".join(lines)
