"""Reports of runs that are not finished yet, merged directories, and the CLI around them."""

import json

import pytest

from opspilot_evals import cli
from opspilot_evals.budget import TokenBudget
from opspilot_evals.journal import RunStore
from opspilot_evals.report import build_report, render_markdown
from opspilot_evals.scoring import mean_interval, wilson_interval
from tests.evals.support import IDS, MeteredPlaybook, ProviderError, new_store, run


def test_wilson_interval_matches_published_values():
    assert wilson_interval(0, 10) == (0.0, 0.2775)
    assert wilson_interval(10, 10) == (0.7225, 1.0)
    assert wilson_interval(31, 31) == (0.8897, 1.0)
    assert wilson_interval(9, 12) == (0.4677, 0.9111)
    assert wilson_interval(0, 0) is None


def test_mean_interval_uses_students_t():
    # mean 5, standard error 1.5811 / sqrt(5) = 0.7071, t(4) = 2.776: 5 +/- 1.9629
    assert mean_interval([3, 4, 5, 6, 7]) == (3.0371, 6.9629)
    assert mean_interval([4.0]) is None
    # Cut to what the metric can take: two runs' tool-call precision, say.
    assert mean_interval([0.78, 1.0], 0.0, 1.0) == (0.0, 1.0)


def test_the_budget_estimate_and_its_basis():
    budget = TokenBudget(max_tokens=50_000, initial_estimate=40_000)
    assert budget.estimate() == (40_000, "the default before any run completed")
    budget.observe(31_000)
    budget.observe(36_500)
    budget.observe(29_000)
    assert budget.estimate() == (36_500, "the most a completed run of this benchmark used")
    budget.spend(13_500)
    assert budget.fits_next()  # 13,500 + 36,500 <= 50,000
    budget.spend(1)
    assert not budget.fits_next()
    assert TokenBudget(scenario_tokens=1_000).estimate() == (1_000, "set with --scenario-tokens")
    assert TokenBudget().fits_next()  # no budget, no limit


async def test_a_partial_report_shows_coverage_intervals_and_fault_types(tmp_path):
    store = new_store(tmp_path / "run", repeats=3)
    report = await run(
        store, MeteredPlaybook(), TokenBudget(max_tokens=14_000, scenario_tokens=4_400)
    )

    summary = report["summary"]
    assert summary["partial"] is True
    assert report["run"]["status"] == "partial"
    coverage = summary["coverage"]
    assert coverage["planned_runs"] == 9
    assert coverage["counted_runs"] == 3
    assert coverage["scenarios_covered"] == 3  # round by round, so every scenario once already
    assert coverage["not_started"] == 6
    assert coverage["remaining_tokens_estimate"] == 6 * 4_400
    assert summary["intervals"]["root_cause_accuracy"] == {
        "successes": 3,
        "n": 3,
        "interval": (0.4385, 1.0),
    }
    by_type = summary["by_fault_type"]
    assert list(by_type) == ["latency_spike", "db_pool_exhaustion", "bad_config_deploy"]
    assert by_type["latency_spike"]["planned_runs"] == 3
    assert by_type["latency_spike"]["runs"] == 1
    assert by_type["latency_spike"]["root_cause_accuracy"] == 1.0
    assert by_type["bad_config_deploy"]["category"] == "bad_deploy"

    markdown = (store.path / "summary.md").read_text()
    assert "**Partial run: 3 of 9 scenario runs (3 of 3 scenarios, 3 repeats each)." in markdown
    assert "| Root-cause accuracy (service and category) | 100% (3 of 3) | 44% to 100% |" in (
        markdown
    )
    assert "## By fault type" in markdown
    assert "| latency_spike | latency | 1 of 3 | 100% (1 of 1) |" in markdown
    assert "- Left: 6 scenario runs (0 to be tried again after an error)" in markdown
    assert "about 26,400 tokens at 4,400 per run, about 2 more days at 14,000 tokens a day" in (
        markdown
    )
    assert "## Sessions" in markdown
    assert "| Scenario | Repeat |" in markdown

    done = await run(RunStore.open(store.path), MeteredPlaybook())
    markdown = render_markdown(done)
    assert "Partial run" not in markdown
    assert "Complete: all 9 scenario runs (3 of 3 scenarios, 3 repeats each)." in markdown


async def test_merging_directories_counts_each_scenario_run_once(tmp_path):
    first = new_store(tmp_path / "day1")
    await run(first, MeteredPlaybook(), TokenBudget(max_tokens=9_000, scenario_tokens=4_400))
    # The next day was started into a copy of the first directory by mistake, then completed.
    second = tmp_path / "day2"
    second.mkdir()
    for name in ("run.json", "results.jsonl", "sessions.jsonl"):
        (second / name).write_bytes((first.path / name).read_bytes())
    await run(RunStore.open(second), MeteredPlaybook())

    merged_dir = tmp_path / "merged"
    assert cli.report_main([str(first.path), str(second), "--out-dir", str(merged_dir)]) == 0
    merged = json.loads((merged_dir / "results.json").read_text())
    summary = merged["summary"]
    assert summary["scenarios"] == 3
    assert summary["partial"] is False
    assert summary["coverage"]["duplicates_ignored"] == 2  # day 1's two runs, copied
    assert sorted(r["scenario"] for r in merged["results"]) == sorted(IDS)
    # The merged directory is a run directory like any other: resuming it finds nothing to do.
    again = await run(RunStore.open(merged_dir), MeteredPlaybook())
    assert again["summary"]["scenarios"] == 3


async def test_runs_that_measure_different_things_are_not_merged(tmp_path, capsys):
    one = new_store(tmp_path / "one", ids=IDS[:1])
    other = new_store(tmp_path / "other", ids=IDS[:1], repeats=2)
    code = cli.report_main([str(one.path), str(other.path), "--out-dir", str(tmp_path / "m")])
    assert code == 2
    assert "repeats 1 vs 2" in capsys.readouterr().err
    assert cli.report_main([str(one.path), str(other.path)]) == 2
    assert "needs --out-dir" in capsys.readouterr().err


async def test_report_rebuilds_from_results_jsonl_and_skips_a_line_cut_short(tmp_path):
    store = new_store(tmp_path / "run")
    await run(store, MeteredPlaybook(), TokenBudget(max_tokens=9_000, scenario_tokens=4_400))
    with (store.path / "results.jsonl").open("a") as handle:
        handle.write('{"scenario": "storefront-bad-config-deploy", "repeat": 0, "err')  # a crash
    (store.path / "results.json").unlink()

    assert cli.report_main([str(store.path)]) == 0
    rebuilt = json.loads((store.path / "results.json").read_text())
    assert rebuilt["summary"]["coverage"]["counted_runs"] == 2

    # The next record starts on a line of its own, after the one cut short.
    await run(RunStore.open(store.path), MeteredPlaybook())
    assert len(store.records()) == 3
    assert (
        build_report(store.plan, store.records(), store.sessions())["summary"]["partial"] is False
    )


async def test_resume_keeps_the_runs_own_settings(tmp_path, capsys):
    store = new_store(tmp_path / "run", ids=IDS[:1])
    args = cli.parse_args(["--resume", str(store.path), "--repeats", "3", "--only", IDS[0]])
    assert await cli._main(args) == 2
    err = capsys.readouterr().err
    assert "--repeats 3 (this run uses 1)" in err
    assert "--only" in err

    args = cli.parse_args(["--resume", str(tmp_path / "nothing-here")])
    assert await cli._main(args) == 2
    assert "holds no run" in capsys.readouterr().err


async def test_a_new_run_refuses_a_directory_that_holds_one(tmp_path, capsys):
    store = new_store(tmp_path / "run", ids=IDS[:1])
    args = cli.parse_args(["--only", IDS[0], "--out-dir", str(store.path)])
    assert await cli._main(args) == 2
    assert f"continue it with --resume {store.path}" in capsys.readouterr().err


async def test_resume_refuses_changed_scenarios(tmp_path, capsys):
    store = new_store(tmp_path / "run", ids=IDS[:1])
    raw = json.loads((store.path / "run.json").read_text())
    raw["scenarios"][0]["fingerprint"] = "0" * 16
    (store.path / "run.json").write_text(json.dumps(raw))
    assert await cli._main(cli.parse_args(["--resume", str(store.path)])) == 2
    assert "scenario definitions changed since this run started" in capsys.readouterr().err


async def test_the_cli_resumes_and_fail_under_rejects_a_partial_run(tmp_path, capsys):
    out = tmp_path / "run"
    first = cli.parse_args(
        [
            "--only",
            ",".join(IDS[:2]),
            "--out-dir",
            str(out),
            "--max-tokens",
            "1",
            "--fail-under",
            "1",
        ]
    )
    assert await cli._main(first) == 1  # the playbook's first run would need 40,000 tokens
    err = capsys.readouterr().err
    assert "FAIL: the run is partial (0 of 2 scenario runs have a result)" in err
    assert f"Continue with: opspilot-eval --resume {out} --max-tokens 1" in err

    assert await cli._main(cli.parse_args(["--resume", str(out), "--fail-under", "1"])) == 0
    report = json.loads((out / "results.json").read_text())
    assert report["summary"]["scenarios"] == 2
    assert [s["reason"] for s in report["run"]["sessions"]] == ["token_budget", "complete"]


@pytest.mark.parametrize(("status", "reason"), [(429, "rate_limited"), (401, "provider_refused")])
async def test_a_run_the_provider_stopped_exits_with_its_own_code(
    tmp_path, monkeypatch, capsys, status, reason
):
    model = MeteredPlaybook(fail_calls=frozenset({2}), failure=ProviderError(status))
    monkeypatch.setattr(cli, "build_model", lambda spec, **kwargs: model)
    out = tmp_path / "run"
    args = cli.parse_args(["--only", ",".join(IDS[:2]), "--out-dir", str(out)])
    assert await cli._main(args) == cli.EXIT_PROVIDER_STOP
    assert f"Stopped ({reason})" in capsys.readouterr().err
    assert len(RunStore.open(out).records()) == 1


async def test_a_session_that_was_killed_is_reported_as_such(tmp_path):
    store = new_store(tmp_path / "run")
    await run(store, MeteredPlaybook(), TokenBudget(max_tokens=5_000, scenario_tokens=4_400))
    # A later session that died before it could write its stop event (kill -9, power loss).
    store.log_session({"event": "start", "session": "killed", "at": "9999-01-01T00:00:00Z"})
    markdown = render_markdown(build_report(store.plan, store.records(), store.sessions()))
    assert "- The last session has no stop record: it was killed or crashed" in markdown
    assert "| no stop record (killed or crashed) |" in markdown
