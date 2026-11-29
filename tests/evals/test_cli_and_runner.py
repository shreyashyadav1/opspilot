"""What a run includes, skips and keeps when a scenario cannot be set up."""

import json
from pathlib import Path

import pytest

from opspilot_agent.llm.fake import PlaybookChatModel
from opspilot_agent.runner import approve_all
from opspilot_evals import cli
from opspilot_evals.environments import Prepared, SimulatedEnvironment
from opspilot_evals.runner import run_benchmark
from opspilot_evals.scenario import Scenario, load_scenarios
from opspilot_evals.scoring import Pricing

SCENARIOS = Path(__file__).resolve().parents[2] / "evals" / "scenarios"
NOT_LIVE = {
    "postgres-outage",
    "postgres-lock-contention-orders-config-change",
    "orders-db-pool-exhaustion-database-alert",
}


def test_live_runs_leave_out_what_the_live_stack_cannot_do():
    scenarios = load_scenarios(SCENARIOS)
    kept, skipped = cli.select_for("live", scenarios)
    assert set(skipped) == NOT_LIVE
    assert "cannot inject postgres_outage" in skipped["postgres-outage"]
    assert "collects no metrics for postgres" in skipped["orders-db-pool-exhaustion-database-alert"]
    assert len(kept) == len(scenarios) - len(NOT_LIVE)
    assert cli.select_for("simulated", scenarios) == (scenarios, {})


async def test_a_live_run_with_nothing_left_to_run_stops(capsys):
    args = cli.parse_args(["--env", "live", "--only", "postgres-outage"])
    assert await cli._main(args) == 2
    err = capsys.readouterr().err
    assert "Skipping postgres-outage: the control plane cannot inject postgres_outage" in err


async def test_skipped_scenarios_are_recorded_in_the_report(tmp_path, monkeypatch):
    real_run_benchmark = run_benchmark
    seen = {}

    async def in_simulation(scenarios, environment, *args, **kwargs):
        # The selection the live run would make, executed against simulated telemetry.
        seen["ids"] = [s.id for s in scenarios]
        return await real_run_benchmark(
            scenarios, SimulatedEnvironment(tmp_path / "sim"), *args, **kwargs
        )

    monkeypatch.setattr(cli, "run_benchmark", in_simulation)
    only = "orders-db-pool-exhaustion,orders-db-pool-exhaustion-database-alert"
    out = tmp_path / "out"
    args = cli.parse_args(["--env", "live", "--only", only, "--out-dir", str(out)])
    assert await cli._main(args) == 0
    assert seen["ids"] == ["orders-db-pool-exhaustion"]
    run = json.loads((out / "results.json").read_text())
    assert list(run["run"]["skipped"]) == ["orders-db-pool-exhaustion-database-alert"]
    summary = (out / "summary.md").read_text()
    assert "Skipped, cannot run in this environment yet (1)" in summary
    assert "`orders-db-pool-exhaustion-database-alert`" in summary


class FailsToPrepare(SimulatedEnvironment):
    """Simulated, except that one scenario cannot be set up (say, the control plane refused)."""

    def __init__(self, workdir: Path, broken: str) -> None:
        super().__init__(workdir)
        self.broken = broken
        self.cleanups = 0

    async def prepare(self, scenario: Scenario) -> Prepared:
        if scenario.id == self.broken:
            raise RuntimeError("control plane /chaos/faults failed")
        return await super().prepare(scenario)

    async def cleanup(self) -> None:
        self.cleanups += 1


async def test_a_scenario_that_cannot_be_set_up_does_not_discard_the_others(tmp_path):
    ids = ["payments-outage", "orders-bad-config-deploy"]
    environment = FailsToPrepare(tmp_path, broken="payments-outage")
    run = await run_benchmark(
        load_scenarios(SCENARIOS, ids),
        environment,
        PlaybookChatModel(),
        "fake:playbook",
        approve_all,
        "approve",
        Pricing(input=0.0, output=0.0),
    )
    results = {r["scenario"]: r for r in run["results"]}
    assert results["payments-outage"]["error"] == (
        "setup failed: RuntimeError: control plane /chaos/faults failed"
    )
    assert results["payments-outage"]["score"]["root_cause_correct"] is False
    assert results["orders-bad-config-deploy"]["error"] is None
    assert results["orders-bad-config-deploy"]["score"]["root_cause_correct"] is True
    assert run["summary"]["errors"] == 1
    # Cleanup still runs after the failed setup, so a half-applied fault is not left behind.
    assert environment.cleanups == 2


@pytest.mark.parametrize("scenario_id", sorted(NOT_LIVE))
def test_every_scenario_the_live_stack_cannot_run_says_why(scenario_id):
    _, skipped = cli.select_for("live", load_scenarios(SCENARIOS, [scenario_id]))
    assert skipped[scenario_id]
