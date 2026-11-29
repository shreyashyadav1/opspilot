"""The simulated backend must reproduce each fault's signature, deterministically."""

import pytest
from pydantic import ValidationError

from opspilot_mcp.backends.simulated import Distractor, FaultSpec, SimulatedBackend
from opspilot_mcp.logsearch import search_logs
from opspilot_mcp.metrics import summarize_metric


async def latest(backend: SimulatedBackend, service: str, metric: str) -> float | None:
    series = await backend.metric_series(service, metric, 15)
    return summarize_metric(service, metric, 15, series)["series"][0]["latest"]


async def error_messages(backend: SimulatedBackend, service: str) -> str:
    result = search_logs(await backend.log_entries(service, 15), level="ERROR")
    return " | ".join(m["example"] for m in result["top_messages"])


async def test_healthy_system_has_no_errors_or_recent_deploys(simulate):
    backend = simulate()
    assert {(await backend.health(s)).status for s in ("storefront", "orders", "payments")} == {
        "healthy"
    }
    assert await error_messages(backend, "storefront") == ""
    assert await backend.deploys(None, 60) == []


async def test_payments_latency_spike_propagates_to_callers(simulate):
    backend = simulate("latency_spike", "payments")
    for service in ("payments", "orders", "storefront"):
        assert await latest(backend, service, "latency_p95") > 1000
    assert await latest(backend, "payments", "error_rate") < 0.05
    slow = search_logs(await backend.log_entries("orders", 15), query="slow call")
    assert slow["total_matched"] > 0


async def test_pool_exhaustion_signature(simulate):
    backend = simulate("db_pool_exhaustion", "orders")
    health = await backend.health("orders")
    assert health.status == "unhealthy"
    assert health.failing_components == ["db"]
    assert await latest(backend, "orders", "db_pool_active") == 5
    assert await latest(backend, "orders", "db_pool_pending") > 0
    assert "Connection is not available" in await error_messages(backend, "orders")
    # The database itself is fine: the leaked connections are open but idle.
    assert (await backend.health("postgres")).status == "healthy"
    assert await latest(backend, "postgres", "pg_lock_waits") == 0
    assert await latest(backend, "postgres", "pg_longest_transaction_s") < 1


async def test_postgres_outage_looks_like_a_pool_problem_from_orders_only(simulate):
    backend = simulate("postgres_outage", "postgres")
    postgres = await backend.health("postgres")
    assert postgres.status == "unreachable"
    assert await latest(backend, "postgres", "up") == 0
    assert await latest(backend, "postgres", "pg_connections") is None
    orders = await backend.health("orders")
    assert orders.status == "unhealthy"
    assert orders.failing_components == ["db"]
    # Threads wait for a connection, but the pool is empty rather than full.
    assert await latest(backend, "orders", "db_pool_active") == 0
    assert await latest(backend, "orders", "db_pool_pending") > 0
    errors = await error_messages(backend, "orders")
    assert "Connection refused" in errors
    assert "Connection is not available" not in errors
    warnings = search_logs(await backend.log_entries("orders", 15), level="WARN")
    assert any("Failed to validate connection" in m["example"] for m in warnings["top_messages"])


async def test_lock_contention_shows_only_in_the_database_metrics(simulate):
    backend = simulate("db_lock_contention", "postgres")
    assert (await backend.health("postgres")).status == "healthy"
    assert await latest(backend, "postgres", "up") == 1
    assert await latest(backend, "postgres", "pg_lock_waits") == 5
    # The blocking transaction has been open since the incident began (4 minutes ago).
    assert await latest(backend, "postgres", "pg_longest_transaction_s") > 200
    # From orders it reads like its own pool ran dry, leak warnings included.
    orders = await backend.health("orders")
    assert orders.failing_components == ["db"]
    assert await latest(backend, "orders", "db_pool_active") == 5
    assert "Connection is not available" in await error_messages(backend, "orders")
    # Leak detection names request threads stuck in the insert, not the export job.
    leaks = [e for e in await backend.log_entries("orders", 15) if "leak detection" in e.message]
    assert len(leaks) == 5
    for entry in leaks:
        assert "http-nio-8080-exec" in entry.message
        assert entry.stack_trace is not None
        assert "OrderService.create" in entry.stack_trace
        assert "OrderExportJob" not in entry.stack_trace


@pytest.mark.parametrize(
    ("fault_type", "target"),
    [
        ("postgres_outage", "orders"),
        ("db_lock_contention", "orders"),
        ("latency_spike", "postgres"),
    ],
)
def test_database_faults_target_only_the_database(fault_type, target):
    with pytest.raises(ValidationError, match="cannot target"):
        FaultSpec(type=fault_type, target=target)


async def test_memory_leak_grows_memory_then_fails_every_request(simulate):
    backend = simulate("memory_leak", "payments")
    series = await backend.metric_series("payments", "memory_used_mb", 15)
    summary = summarize_metric("payments", "memory_used_mb", 15, series)["series"][0]
    assert summary["baseline"] < 70
    assert 125 < summary["latest"] < 135  # baseline plus the 64 MB budget
    assert summary["trend"] == "rising"
    assert await latest(backend, "orders", "memory_used_mb") < 125
    assert await latest(backend, "payments", "error_rate") > 0.9
    assert (await backend.health("payments")).status == "healthy"
    errors = search_logs(await backend.log_entries("payments", 15), level="ERROR")
    assert {r["error_type"] for r in errors["recent"]} == {"MemoryError"}
    assert "returned HTTP 500" in await error_messages(backend, "orders")


async def test_memory_leak_is_silent_until_the_budget_is_used(simulate):
    # One minute in, payments has retained about 33 of its 64 MB.
    backend = simulate("memory_leak", "payments", onset_minutes_ago=1)
    assert 90 < await latest(backend, "payments", "memory_used_mb") < 110
    assert await latest(backend, "payments", "error_rate") < 0.01
    assert await error_messages(backend, "payments") == ""


async def test_storefront_memory_leak_stops_its_downstream_traffic(simulate):
    backend = simulate("memory_leak", "storefront")
    assert await latest(backend, "storefront", "error_rate") > 0.9
    assert await latest(backend, "orders", "request_rate") is None or (
        await latest(backend, "orders", "request_rate") < 0.1
    )
    assert "Unhandled exception" in await error_messages(backend, "storefront")


async def test_payments_outage_stops_its_telemetry(simulate):
    backend = simulate("dependency_outage", "payments")
    assert await latest(backend, "payments", "up") == 0
    series = await backend.metric_series("payments", "error_rate", 15)
    summary = summarize_metric("payments", "error_rate", 15, series)["series"][0]
    assert summary["latest"] is None
    assert summary["trend"] == "no recent data"
    assert summary["last_value"] == 0.0
    assert (await backend.health("payments")).http_status == 503
    recent = await backend.log_entries("payments", 2)
    assert recent == []
    assert "returned HTTP 503" in await error_messages(backend, "orders")


async def test_bad_orders_deploy_starves_payments_of_traffic(simulate):
    backend = simulate("bad_config_deploy", "orders")
    [deploy] = await backend.deploys("orders", 30)
    assert deploy.config_diff["payments.base-url"]["to"] == "http://payments-v2:8080"
    assert await latest(backend, "payments", "request_rate") < 0.1
    assert "UnknownHostException: payments-v2" in await error_messages(backend, "orders")


async def test_rollback_resolves_only_the_bad_deploy(simulate):
    backend = simulate("bad_config_deploy", "payments")
    await backend.rollback("storefront", "unrelated rollback")
    assert not backend.resolved
    event = await backend.rollback("payments", "rounding errors since 3.2.1")
    assert (event.version, event.previous_version) == ("3.2.0", "3.2.1")
    assert backend.resolved
    assert await latest(backend, "payments", "error_rate") < 0.05


async def test_distractor_deploy_is_benign(simulate):
    backend = simulate("error_spike", "orders", distractors=[Distractor(service="payments")])
    [deploy] = await backend.deploys(None, 30)
    assert deploy.service == "payments"
    assert deploy.config_diff == {}


async def test_config_distractor_shows_a_harmless_config_diff(simulate):
    backend = simulate(
        "dependency_outage",
        "payments",
        distractors=[Distractor(type="config_deploy", service="orders", minutes_ago=7)],
    )
    [deploy] = await backend.deploys(None, 30)
    assert (deploy.service, deploy.version, deploy.previous_version) == ("orders", "1.8.4", "1.8.3")
    assert deploy.config_diff == {"payments.timeout-ms": {"from": 2000, "to": 3000}}
    # Rolling the distractor back is allowed but leaves the fault in place.
    await backend.rollback("orders", "suspected timeout change")
    assert not backend.resolved
    assert (await backend.health("payments")).status == "unhealthy"


def test_config_distractor_needs_a_harmless_change_for_the_service():
    with pytest.raises(ValidationError, match="no harmless config change"):
        Distractor(type="config_deploy", service="payments")


async def test_rollback_after_an_earlier_deploy_of_the_same_service(simulate):
    backend = simulate(
        "bad_config_deploy",
        "payments",
        distractors=[Distractor(service="payments", minutes_ago=50)],
    )
    deploys = sorted(await backend.deploys("payments", 60), key=lambda d: d.deployed_at)
    assert [(d.version, bool(d.config_diff)) for d in deploys] == [
        ("3.2.1", False),
        ("3.2.2", True),
    ]
    event = await backend.rollback("payments", "rounding errors since 3.2.2")
    assert (event.version, event.previous_version) == ("3.2.1", "3.2.2")
    assert backend.resolved


@pytest.mark.parametrize(
    ("fault_type", "target"),
    [
        ("error_spike", "storefront"),
        ("bad_config_deploy", "storefront"),
        ("dependency_outage", "orders"),
        ("error_spike", "payments"),
    ],
)
async def test_output_is_deterministic(simulate, fault_type, target):
    first, second = simulate(fault_type, target), simulate(fault_type, target)
    assert await first.log_entries("storefront", 15) == await second.log_entries("storefront", 15)
    assert await first.metric_series("storefront", "error_rate", 15) == (
        await second.metric_series("storefront", "error_rate", 15)
    )
