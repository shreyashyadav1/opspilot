"""The MCP tool surface, exercised through a real client session (in memory)."""

import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from opspilot_mcp.backends.live import LiveBackend, LiveSettings
from opspilot_mcp.server import WRITE_TOOLS, build_server


@pytest.fixture
def server(simulate):
    return build_server(simulate("bad_config_deploy", "orders"))


async def call(server, name: str, args: dict) -> tuple[bool, dict | str]:
    # One session per call keeps each anyio task group inside a single test task; the
    # backend (and its state) is shared through the server object.
    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool(name, args)
    text = result.content[0].text
    return result.isError, text if result.isError else json.loads(text)


async def test_tools_are_annotated_read_only_or_destructive(server):
    async with create_connected_server_and_client_session(server) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
    assert set(tools) == {
        "get_service_health",
        "query_metric",
        "search_logs",
        "get_recent_deploys",
        "rollback_deploy",
    }
    for name, tool in tools.items():
        assert tool.annotations.readOnlyHint is (name not in WRITE_TOOLS)
        assert tool.annotations.destructiveHint is (name in WRITE_TOOLS)


async def test_health_of_all_services(server):
    error, payload = await call(server, "get_service_health", {})
    assert not error
    services = [s["service"] for s in payload["services"]]
    assert services == ["storefront", "orders", "payments", "postgres"]


async def query_metric_tool(backend):
    async with create_connected_server_and_client_session(build_server(backend)) as session:
        tools = (await session.list_tools()).tools
    return next(t for t in tools if t.name == "query_metric")


async def test_query_metric_offers_only_what_the_backend_serves(simulate):
    simulated = await query_metric_tool(simulate())
    props = simulated.inputSchema["properties"]
    assert "postgres" in props["service"]["enum"]
    assert {"pg_lock_waits", "pg_longest_transaction_s"} <= set(props["metric"]["enum"])
    assert "- postgres: pg_connections" in simulated.description

    # The live stack runs no Postgres exporter: postgres is not offered, nor any pg_* metric.
    backend = LiveBackend(LiveSettings())
    live = await query_metric_tool(backend)
    await backend.aclose()
    props = live.inputSchema["properties"]
    assert props["service"]["enum"] == ["storefront", "orders", "payments"]
    assert not [m for m in props["metric"]["enum"] if m.startswith("pg_")]
    assert "No metrics are collected for postgres here" in live.description
    assert "pg_lock_waits" not in live.description


async def test_one_broken_health_check_does_not_hide_the_others(simulate):
    backend = simulate()
    healthy = backend.health

    async def health(service: str):
        if service == "postgres":
            raise OverflowError("port must be 0-65535")
        return await healthy(service)

    backend.health = health
    error, payload = await call(build_server(backend), "get_service_health", {})
    assert not error
    reports = {s["service"]: s for s in payload["services"]}
    assert reports["postgres"]["status"] == "unreachable"
    assert reports["postgres"]["detail"] == "health check failed: OverflowError"
    assert {reports[s]["status"] for s in ("storefront", "orders", "payments")} == {"healthy"}


async def test_postgres_has_health_and_server_metrics_but_no_logs_or_deploys(server):
    error, payload = await call(server, "get_service_health", {"service": "postgres"})
    assert not error
    assert payload["services"][0]["status"] == "healthy"
    error, metric = await call(
        server, "query_metric", {"service": "postgres", "metric": "pg_lock_waits"}
    )
    assert not error
    assert metric["unit"] == "sessions"
    for name, args in [
        ("search_logs", {"service": "postgres"}),
        ("get_recent_deploys", {"service": "postgres"}),
        ("rollback_deploy", {"service": "postgres", "reason": "the database looks broken"}),
    ]:
        error, message = await call(server, name, args)
        assert error, name
        assert "Input should be" in message


async def test_metric_and_log_results_are_compact_json(server):
    error, metric = await call(
        server, "query_metric", {"service": "orders", "metric": "error_rate"}
    )
    assert not error
    assert metric["series"][0]["trend"] == "rising"
    error, logs = await call(server, "search_logs", {"service": "orders", "level": "ERROR"})
    assert not error
    assert len(json.dumps(logs)) < 6000


@pytest.mark.parametrize(
    ("name", "args", "fragment"),
    [
        ("query_metric", {"service": "orders", "metric": "cpu"}, "Input should be"),
        ("query_metric", {"service": "payments", "metric": "db_pool_active"}, "only available"),
        ("query_metric", {"service": "orders", "metric": "pg_lock_waits"}, "only available"),
        ("query_metric", {"service": "postgres", "metric": "error_rate"}, "only available"),
        ("search_logs", {"service": "billing"}, "Input should be"),
        ("search_logs", {"service": "orders", "since_minutes": 600}, "less than or equal"),
        ("rollback_deploy", {"service": "orders", "reason": "x"}, "at least 10"),
    ],
)
async def test_invalid_arguments_return_recoverable_errors(server, name, args, fragment):
    error, message = await call(server, name, args)
    assert error
    assert fragment in message


async def test_rollback_records_event(server):
    error, payload = await call(
        server, "rollback_deploy", {"service": "orders", "reason": "payments-v2 does not resolve"}
    )
    assert not error
    assert payload["event"]["kind"] == "rollback"
    _, deploys = await call(
        server, "get_recent_deploys", {"service": "orders", "since_minutes": 30}
    )
    assert [d["kind"] for d in deploys["deploys"]] == ["rollback", "deploy"]
