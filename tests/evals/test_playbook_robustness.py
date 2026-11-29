"""The playbook against an in-memory MCP server, beyond the happy path of the CI benchmark.

It must ask only for what the tool surface offers (the live stack collects no Postgres metrics),
and it must not blame postgres on the word of postgres' own health check alone, which can be
aimed at the wrong address.
"""

import zlib
from pathlib import Path

import pytest
from langchain_mcp_adapters.tools import load_mcp_tools
from mcp.shared.memory import create_connected_server_and_client_session

from opspilot_agent.llm.fake import PlaybookChatModel
from opspilot_agent.mcp_client import ToolSet
from opspilot_agent.prompts import alert_message
from opspilot_agent.runner import InvestigationResult, reject_all, run_investigation
from opspilot_evals.scenario import Scenario, load_scenarios
from opspilot_mcp.backends.live import served_metrics
from opspilot_mcp.backends.simulated import SimulatedBackend, SimulationSpec
from opspilot_mcp.models import HealthReport
from opspilot_mcp.server import build_server

SCENARIOS = load_scenarios(Path(__file__).resolve().parents[2] / "evals" / "scenarios")


class LiveShaped(SimulatedBackend):
    """Simulated telemetry, offered the way the live stack can offer it: no postgres metrics."""

    def metrics_for(self, component: str) -> tuple[str, ...]:
        return served_metrics(component)


class WrongProbeAddress(SimulatedBackend):
    """postgres' health check reaches nothing, whatever the database is doing."""

    async def health(self, service: str) -> HealthReport:
        if service == "postgres":
            return HealthReport(
                service=service, status="unreachable", detail="connection failed: OSError"
            )
        return await super().health(service)


def backend_for(scenario: Scenario, kind: type[SimulatedBackend]) -> SimulatedBackend:
    spec = SimulationSpec(
        fault=scenario.fault,
        distractors=scenario.distractors,
        seed=zlib.crc32(scenario.id.encode()),
    )
    return kind(spec)


async def investigate(scenario: Scenario, backend: SimulatedBackend) -> InvestigationResult:
    alert = alert_message(
        scenario.alert.title, scenario.alert.service, scenario.alert.details, started_minutes_ago=4
    )
    async with create_connected_server_and_client_session(build_server(backend)) as session:
        tools = ToolSet.from_tools(await load_mcp_tools(session))
        return await run_investigation(alert, PlaybookChatModel(), tools, reject_all)


def by_id(scenario_id: str) -> Scenario:
    return next(s for s in SCENARIOS if s.id == scenario_id)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.id)
async def test_a_wrong_postgres_health_check_does_not_move_the_blame(scenario):
    result = await investigate(scenario, backend_for(scenario, WrongProbeAddress))
    assert result.diagnosis is not None
    found = (result.diagnosis.root_cause_service, result.diagnosis.category.value)
    assert found == (scenario.expected.root_cause_service, scenario.expected.category.value)


@pytest.mark.parametrize(
    "scenario_id",
    ["orders-db-pool-exhaustion", "orders-db-pool-exhaustion-database-alert", "postgres-outage"],
)
async def test_without_postgres_metrics_the_playbook_asks_for_none(scenario_id):
    scenario = by_id(scenario_id)
    result = await investigate(scenario, backend_for(scenario, LiveShaped))
    calls = result.tool_calls
    assert all(call["ok"] for call in calls), [c for c in calls if not c["ok"]]
    assert not [c for c in calls if (c.get("args") or {}).get("service") == "postgres"]
    assert result.diagnosis is not None
    # An outage still shows: postgres fails its check and orders cannot open a connection.
    found = (result.diagnosis.root_cause_service, result.diagnosis.category.value)
    assert found == (scenario.expected.root_cause_service, scenario.expected.category.value)


async def test_a_lock_held_longer_than_the_metric_window_is_still_found():
    scenario = by_id("postgres-lock-contention-orders-config-change")
    # Held for 25 minutes: every point of the 15-minute window shows the same lock waits.
    spec = SimulationSpec(fault=scenario.fault, onset_minutes_ago=25, seed=3)
    result = await investigate(scenario, SimulatedBackend(spec))
    assert result.diagnosis is not None
    assert (result.diagnosis.root_cause_service, result.diagnosis.category.value) == (
        "postgres",
        "latency",
    )
