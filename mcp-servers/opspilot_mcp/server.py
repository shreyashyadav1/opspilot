"""The OpsPilot observability MCP server.

Four read-only investigation tools and one write tool. Read tools are annotated
`readOnlyHint=True`; `rollback_deploy` is annotated `destructiveHint=True`, and the agent only
calls it after a human approves. Every argument is validated against an enum or a bounded range
before a backend is called, and results are compact JSON summaries.

query_metric offers only what the backend can serve: its `service` and `metric` choices and its
description are built from the backend at startup. That is why annotations here are evaluated
eagerly (no `from __future__ import annotations`): FastMCP reads the parameter types from the
signature, and those types are local to build_server.
"""

import json
import logging
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from opentelemetry import trace
from pydantic import Field

from opspilot_mcp.backends.base import TelemetryBackend
from opspilot_mcp.catalog import CATALOG, COMPONENTS, ComponentName, ServiceName
from opspilot_mcp.logsearch import search_logs as run_log_search
from opspilot_mcp.metrics import METRIC_NAMES, METRICS, summarize_metric
from opspilot_mcp.models import BackendError, HealthReport, LogLevel
from opspilot_observability.tracing import context_from_environ

READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)
DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False
)
WRITE_TOOLS = frozenset({"rollback_deploy"})
log = logging.getLogger(__name__)

INSTRUCTIONS = (
    "Observability tools for the OpsPilot demo system (storefront -> orders -> postgres and "
    "payments). Start broad (health, recent deploys), then narrow down with metrics and logs. "
    "rollback_deploy changes production state and must only be called after human approval."
)


def _result(payload: dict[str, Any]) -> CallToolResult:
    """Compact JSON for the model plus the same payload as structured content."""
    text = json.dumps(payload, separators=(",", ":"), default=str)
    trace.get_current_span().set_attribute("opspilot.tool.result_size", len(text))
    return CallToolResult(content=[TextContent(type="text", text=text)], structuredContent=payload)


# What the less obvious metrics mean, for the query_metric description; a note is included
# only if the metric it explains is served.
_METRIC_NOTES = {
    "error_rate": "error_rate is the share of 5xx (0-1)",
    "upstream_error_rate": "upstream_* cover outbound calls, per dependency",
    "db_pool_active": "db_pool_* is orders' connection pool",
    "pg_lock_waits": "pg_lock_waits counts sessions waiting for a lock another session holds",
    "pg_longest_transaction_s": "pg_longest_transaction_s is the age of the oldest open "
    "transaction, idle or running",
}


def _metric_description(served: dict[str, tuple[str, ...]]) -> str:
    groups: dict[tuple[str, ...], list[str]] = {}
    for metric in METRIC_NAMES:
        components = tuple(c for c in COMPONENTS if metric in served[c])
        if components:
            groups.setdefault(components, []).append(f"{metric} ({METRICS[metric].unit})")
    lines = [
        "Summarize one metric for a service over the last `window_minutes`.",
        "",
        "Metrics by service:",
        *(f"- {', '.join(c)}: {', '.join(m)}" for c, m in groups.items()),
    ]
    if unserved := [c for c in COMPONENTS if not served[c]]:
        lines.append(
            f"No metrics are collected for {', '.join(unserved)} here; use get_service_health."
        )
    offered = {m for metrics in served.values() for m in metrics}
    notes = [note for metric, note in _METRIC_NOTES.items() if metric in offered]
    up = "up is 1 if the service can be scraped"
    notes.append(up + (" or the database answers" if "up" in served["postgres"] else ""))
    lines += [
        "; ".join(notes) + ".",
        "Returns latest, baseline (median of the first half of the window), min, max, trend "
        "and a few points.",
    ]
    return "\n".join(lines)


def build_server(
    backend: TelemetryBackend,
    name: str = "opspilot-observability",
    tracer_provider: trace.TracerProvider | None = None,
) -> FastMCP:
    mcp = FastMCP(name, instructions=INSTRUCTIONS, log_level="WARNING")
    tracer = (tracer_provider or trace.get_tracer_provider()).get_tracer("opspilot.mcp")
    # Set once at process startup: one MCP server subprocess serves one investigation, so every
    # tool call it handles is a child of that investigation's trace.
    investigation_context = context_from_environ()

    async def _checked_health(service: str) -> HealthReport:
        """One component's health; a check that breaks must not hide the others."""
        try:
            return await backend.health(service)
        except Exception as exc:
            log.warning("health check of %s failed", service, exc_info=True)
            return HealthReport(
                service=service,
                status="unreachable",
                detail=f"health check failed: {type(exc).__name__}",
                depends_on=list(CATALOG[service].depends_on),
            )

    def tool_span(tool: str, **attributes: Any) -> Any:
        return tracer.start_as_current_span(
            f"mcp.tool/{tool}",
            context=investigation_context,
            attributes={"opspilot.tool.name": tool, **attributes},
        )

    @mcp.tool(annotations=READ_ONLY)
    async def get_service_health(service: ComponentName | None = None) -> CallToolResult:
        """Health check results: status (healthy, unhealthy, unreachable), HTTP status,
        latency, running version, failing components and declared dependencies.

        Omit `service` to check every service and the postgres database at once.
        """
        args = json.dumps({"service": service})
        with tool_span("get_service_health", **{"opspilot.tool.args": args}):
            targets = [service] if service else list(COMPONENTS)
            reports = [await _checked_health(s) for s in targets]
            return _result({"services": [r.model_dump(exclude_none=True) for r in reports]})

    served = {component: backend.metrics_for(component) for component in COMPONENTS}
    MetricService = Literal[tuple(c for c in COMPONENTS if served[c])]  # type: ignore[valid-type]
    ServedMetric = Literal[  # type: ignore[valid-type]
        tuple(m for m in METRIC_NAMES if any(m in served[c] for c in COMPONENTS))
    ]

    @mcp.tool(annotations=READ_ONLY, description=_metric_description(served))
    async def query_metric(
        service: MetricService,
        metric: ServedMetric,
        window_minutes: Annotated[int, Field(ge=5, le=60)] = 15,
    ) -> CallToolResult:
        args = {"service": service, "metric": metric, "window_minutes": window_minutes}
        with tool_span("query_metric", **{"opspilot.tool.args": json.dumps(args)}):
            if metric not in served[service]:
                where = ", ".join(c for c in COMPONENTS if metric in served[c])
                raise ToolError(f"{metric} is only available for: {where}")
            try:
                series = await backend.metric_series(service, metric, window_minutes)
            except BackendError as exc:
                raise ToolError(str(exc)) from exc
            return _result(summarize_metric(service, metric, window_minutes, series))

    @mcp.tool(annotations=READ_ONLY)
    async def search_logs(
        service: ServiceName,
        query: Annotated[str | None, Field(max_length=200)] = None,
        level: LogLevel | None = None,
        since_minutes: Annotated[int, Field(ge=1, le=60)] = 15,
        trace_id: Annotated[str | None, Field(pattern="^[0-9a-f]{32}$")] = None,
        limit: Annotated[int, Field(ge=1, le=25)] = 8,
    ) -> CallToolResult:
        """Search a service's structured logs. postgres has no logs here: its errors show up
        in the logs of orders, its only client.

        `query` is a case-insensitive substring matched against message, error type and stack
        trace. `level` is a minimum level (WARN includes ERROR). `trace_id` follows one request
        across services. Returns counts by level, the most frequent message shapes (errors
        first) and the most recent matching records.
        """
        args = {"service": service, "query": query, "level": level, "since_minutes": since_minutes}
        with tool_span("search_logs", **{"opspilot.tool.args": json.dumps(args)}):
            try:
                entries = await backend.log_entries(service, since_minutes)
            except BackendError as exc:
                raise ToolError(str(exc)) from exc
            result = run_log_search(
                entries, query=query, level=level, trace_id=trace_id, limit=limit
            )
            return _result({"service": service, "since_minutes": since_minutes, **result})

    @mcp.tool(annotations=READ_ONLY)
    async def get_recent_deploys(
        service: ServiceName | None = None,
        since_minutes: Annotated[int, Field(ge=5, le=7 * 24 * 60)] = 180,
    ) -> CallToolResult:
        """Deploys and rollbacks, newest first, with version, author, change summary and
        config diff. Omit `service` to see every service."""
        args = {"service": service, "since_minutes": since_minutes}
        with tool_span("get_recent_deploys", **{"opspilot.tool.args": json.dumps(args)}):
            try:
                events = await backend.deploys(service, since_minutes)
            except BackendError as exc:
                raise ToolError(str(exc)) from exc
            events = sorted(events, key=lambda e: e.deployed_at, reverse=True)
            return _result(
                {
                    "since_minutes": since_minutes,
                    "deploys": [e.model_dump(mode="json", exclude_none=True) for e in events],
                }
            )

    @mcp.tool(annotations=DESTRUCTIVE)
    async def rollback_deploy(
        service: ServiceName,
        reason: Annotated[str, Field(min_length=10, max_length=300)],
    ) -> CallToolResult:
        """Roll the service back to the version before its current one. Changes production
        state: call only after a human has approved the action."""
        args = {"service": service, "reason": reason}
        with tool_span("rollback_deploy", **{"opspilot.tool.args": json.dumps(args)}):
            try:
                event = await backend.rollback(service, reason)
            except BackendError as exc:
                raise ToolError(str(exc)) from exc
            return _result({"status": "rolled_back", "event": event.model_dump(mode="json")})

    return mcp
