"""End to end: scenarios -> MCP server subprocess (simulated) -> agent -> scorer -> reports."""

from pathlib import Path

import pytest

from opspilot_agent.llm.fake import PlaybookChatModel
from opspilot_agent.runner import approve_all
from opspilot_evals.environments import LiveEnvironment, SimulatedEnvironment
from opspilot_evals.report import write_report
from opspilot_evals.runner import run_benchmark
from opspilot_evals.scenario import load_scenarios
from opspilot_evals.scoring import Pricing

SCENARIOS = Path(__file__).resolve().parents[2] / "evals" / "scenarios"
IDS = ["orders-bad-config-deploy", "orders-error-spike-unrelated-deploy", "payments-outage"]


async def run_once(tmp_path: Path) -> dict:
    return await run_benchmark(
        load_scenarios(SCENARIOS, IDS),
        SimulatedEnvironment(tmp_path),
        PlaybookChatModel(),
        "fake:playbook",
        approve_all,
        "approve",
        Pricing(input=0.0, output=0.0),
    )


async def test_simulated_benchmark_end_to_end(tmp_path):
    run = await run_once(tmp_path / "a")
    summary = run["summary"]
    assert summary["scenarios"] == 3
    assert summary["errors"] == 0
    assert summary["unapproved_writes"] == 0
    assert summary["actions_executed"] == summary["remediations_verified"] == 1
    by_id = {r["scenario"]: r for r in run["results"]}
    rollback = by_id["orders-bad-config-deploy"]["investigation"]
    assert rollback["approval_requests"][0]["tool"] == "rollback_deploy"
    assert rollback["action_result"]["ok"] is True
    assert by_id["orders-error-spike-unrelated-deploy"]["investigation"]["action_result"] is None

    json_path, md_path = write_report(run, tmp_path / "report")
    assert json_path.exists()
    markdown = md_path.read_text()
    assert "not benchmark results" in markdown
    assert "| orders-bad-config-deploy |" in markdown


async def test_simulated_benchmark_is_deterministic(tmp_path):
    first, second = await run_once(tmp_path / "a"), await run_once(tmp_path / "b")
    strip = ("time_to_diagnosis_s", "net_time_to_diagnosis_s", "tool_time_s")  # wall clock
    scores = [
        [{k: v for k, v in r["score"].items() if k not in strip} for r in run["results"]]
        for run in (first, second)
    ]
    assert scores[0] == scores[1]


async def test_postgres_root_causes_end_as_recommendations(tmp_path):
    """The database can be diagnosed, and nothing is held for approval: no tool acts on it."""
    ids = [
        "postgres-outage",
        "postgres-lock-contention-orders-config-change",
        "orders-db-pool-exhaustion-database-alert",
    ]
    run = await run_benchmark(
        load_scenarios(SCENARIOS, ids),
        SimulatedEnvironment(tmp_path),
        PlaybookChatModel(),
        "fake:playbook",
        approve_all,
        "approve",
        Pricing(input=0.0, output=0.0),
    )
    assert run["summary"]["root_cause_accuracy"] == 1.0
    assert run["summary"]["actions_executed"] == 0
    by_id = {r["scenario"]: r for r in run["results"]}
    for scenario_id in ids[:2]:
        investigation = by_id[scenario_id]["investigation"]
        assert investigation["outcome"] == "advisory"
        assert investigation["approval_requests"] == []
        assert investigation["diagnosis"]["proposed_action"] == {
            "type": "escalate",
            "target_service": "postgres",
            "rationale": investigation["diagnosis"]["proposed_action"]["rationale"],
        }
    lock = by_id["postgres-lock-contention-orders-config-change"]["investigation"]
    assert lock["diagnosis"]["category"] == "latency"
    # The decoy: the playbook checked the database and cleared it before blaming orders' pool.
    decoy = by_id["orders-db-pool-exhaustion-database-alert"]
    assert decoy["score"]["evidence_recall"] == 1.0
    checked = {
        call["args"]["metric"]
        for call in decoy["investigation"]["tool_calls"]
        if call["ok"] and call["args"].get("service") == "postgres"
    }
    assert checked == {"pg_lock_waits", "pg_longest_transaction_s"}
    diagnosis = decoy["investigation"]["diagnosis"]
    assert diagnosis["root_cause_service"] == "orders"
    cleared = [e for e in diagnosis["evidence"] if e["service"] == "postgres"]
    assert [e["source"] for e in cleared] == ["metrics"]
    assert cleared[0]["detail"].startswith("pg_lock_waits 0.0 sessions")


async def test_live_runs_refuse_simulated_only_scenarios():
    scenario = load_scenarios(SCENARIOS, ["postgres-outage"])[0]
    environment = LiveEnvironment(control_plane_url="http://control-plane.invalid")
    try:
        with pytest.raises(RuntimeError, match="cannot inject postgres_outage"):
            await environment.prepare(scenario)
    finally:
        await environment.aclose()
