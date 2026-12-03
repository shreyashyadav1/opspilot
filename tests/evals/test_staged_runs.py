"""Staged runs: results written as they finish, a token budget, resume, and Ctrl-C.

Everything runs the simulated environment with a playbook model that reports token usage, so
the tests are deterministic and need no network.
"""

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from langchain_core.outputs import ChatGeneration, ChatResult

from opspilot_evals.budget import TokenBudget
from opspilot_evals.journal import MAX_TRIES, RunDirError, RunStore, resolve
from opspilot_evals.runner import error_kind
from tests.evals.support import (
    IDS,
    TOKENS_PER_CALL,
    TOKENS_PER_SCENARIO,
    MeteredPlaybook,
    ProviderError,
    new_store,
    run,
)

REPO = Path(__file__).resolve().parents[2]


def keys(store: RunStore) -> list[tuple[str, int]]:
    return [(r["scenario"], r["repeat"]) for r in store.records()]


def last_stop(store: RunStore) -> dict:
    stops = [e for e in store.sessions() if e["event"] == "stop"]
    return stops[-1]


async def test_each_scenario_run_is_on_disk_before_the_next_starts(tmp_path):
    store = new_store(tmp_path / "run")
    seen = []

    class Watching(MeteredPlaybook):
        async def _agenerate(self, messages, *args, **kwargs):
            if self.calls % 4 == 0:  # the first call of a scenario
                seen.append(len(store.records()))
            return await super()._agenerate(messages, *args, **kwargs)

    report = await run(store, Watching())
    assert seen == [0, 1, 2]
    assert keys(store) == [(i, 0) for i in IDS]
    assert [r["tokens"] for r in store.records()] == [TOKENS_PER_SCENARIO] * 3
    assert report["summary"]["partial"] is False
    assert report["run"]["status"] == "complete"
    assert last_stop(store)["reason"] == "complete"
    assert last_stop(store)["tokens_used"] == 3 * TOKENS_PER_SCENARIO


async def test_the_budget_stops_before_a_scenario_that_would_not_fit(tmp_path):
    store = new_store(tmp_path / "run")
    budget = TokenBudget(max_tokens=10_000, scenario_tokens=4_500)
    report = await run(store, MeteredPlaybook(), budget)

    # 4,400 + 4,400 used; a third run would need about 4,500 more, past 10,000.
    assert keys(store) == [(IDS[0], 0), (IDS[1], 0)]
    stop = last_stop(store)
    assert stop["reason"] == "token_budget"
    assert stop["tokens_used"] == 2 * TOKENS_PER_SCENARIO
    assert stop["tokens_left"] == 10_000 - 2 * TOKENS_PER_SCENARIO
    assert stop["next_estimate"] == 4_500
    assert stop["remaining"] == 1
    assert stop["next"] == f"{IDS[2]}#0"
    assert f"{IDS[2]}#0 would need about 4,500 tokens" in stop["detail"]
    coverage = report["summary"]["coverage"]
    assert report["summary"]["partial"] is True
    assert (coverage["counted_runs"], coverage["planned_runs"]) == (2, 3)
    assert coverage["remaining_tokens_estimate"] == TOKENS_PER_SCENARIO
    markdown = (store.path / "summary.md").read_text()
    assert "**Partial run: 2 of 3 scenario runs" in markdown
    assert "Last session stopped (token_budget)" in markdown


async def test_without_a_fixed_estimate_the_budget_uses_the_most_a_run_needed(tmp_path):
    store = new_store(tmp_path / "run")
    # Before any run completed: the initial estimate. Afterwards: 4,400, the most observed.
    budget = TokenBudget(max_tokens=9_000, initial_estimate=5_000)
    await run(store, MeteredPlaybook(), budget)
    assert keys(store) == [(IDS[0], 0), (IDS[1], 0)]
    assert last_stop(store)["next_estimate"] == TOKENS_PER_SCENARIO
    assert "the most a completed run" in last_stop(store)["estimate_basis"]

    # The next session starts from what earlier sessions observed, not from the default.
    resumed = TokenBudget(max_tokens=4_000, initial_estimate=1)
    await run(RunStore.open(store.path), MeteredPlaybook(), resumed)
    assert len(store.records()) == 2
    assert last_stop(store)["reason"] == "token_budget"
    assert last_stop(store)["next_estimate"] == TOKENS_PER_SCENARIO


async def test_resuming_runs_what_is_left_and_counts_every_run_once(tmp_path):
    store = new_store(tmp_path / "run", repeats=2)
    await run(store, MeteredPlaybook(), TokenBudget(max_tokens=14_000, scenario_tokens=4_400))
    # Round by round: every scenario once before any scenario a second time.
    assert keys(store) == [(IDS[0], 0), (IDS[1], 0), (IDS[2], 0)]

    report = await run(RunStore.open(store.path), MeteredPlaybook())
    assert keys(store) == [(i, 0) for i in IDS] + [(i, 1) for i in IDS]
    summary = report["summary"]
    assert summary["partial"] is False
    assert summary["scenarios"] == 6
    assert summary["coverage"]["counted_runs"] == summary["coverage"]["planned_runs"] == 6
    assert summary["coverage"]["duplicates_ignored"] == 0
    assert summary["mean_input_tokens"] == 4_000
    assert [s["reason"] for s in report["run"]["sessions"]] == ["token_budget", "complete"]

    # A third invocation has nothing to do and changes nothing.
    again = await run(RunStore.open(store.path), MeteredPlaybook())
    assert len(store.records()) == 6
    assert again["summary"]["scenarios"] == 6
    assert last_stop(store)["ran"] == 0


async def test_a_second_record_of_the_same_scenario_run_is_not_counted(tmp_path):
    store = new_store(tmp_path / "run", ids=IDS[:1])
    await run(store, MeteredPlaybook())
    [first] = store.records()
    store.append_record({**first, "finished_at": "9999-01-01T00:00:00.000+00:00"})

    report = await run(RunStore.open(store.path), MeteredPlaybook())
    assert report["summary"]["scenarios"] == 1
    assert report["summary"]["coverage"]["duplicates_ignored"] == 1
    assert report["results"][0]["finished_at"] == first["finished_at"]
    assert "Ignored 1 later records" in (store.path / "summary.md").read_text()


async def test_errors_are_tried_again_on_resume_but_finished_investigations_are_not(tmp_path):
    store = new_store(tmp_path / "run")
    # Call 6 is the second turn of the second scenario: after its first step, so the runner does
    # not re-run it on the spot. The first scenario completes.
    first = await run(store, MeteredPlaybook(fail_calls=frozenset({6})))
    errored = [r for r in store.records() if r["error"]]
    assert [r["scenario"] for r in errored] == [IDS[1]]
    assert errored[0]["error_kind"] == "error"
    assert errored[0]["tokens"] == TOKENS_PER_CALL  # the turn before the failure
    assert last_stop(store)["reason"] == "errors_left"
    # The error is not a measurement: the metrics cover the two finished runs only.
    assert first["summary"]["scenarios"] == 2
    assert first["summary"]["errors"] == 1
    assert first["summary"]["partial"] is True
    assert first["summary"]["coverage"]["awaiting_retry"] == 1
    markdown = (store.path / "summary.md").read_text()
    assert f"tried again on resume (try 1 of {MAX_TRIES})" in markdown

    second = await run(RunStore.open(store.path), MeteredPlaybook())
    assert [r["scenario"] for r in store.records()] == [IDS[0], IDS[1], IDS[2], IDS[1]]
    summary = second["summary"]
    assert summary["partial"] is False
    assert summary["scenarios"] == 3
    assert summary["errors"] == 0
    assert summary["rerun_after_error"] == 1
    retried = next(r for r in second["results"] if r["scenario"] == IDS[1])
    assert retried["tries"] == 2
    assert "upstream connect error" in retried["earlier_errors"][0]["error"]


async def test_a_wrong_diagnosis_is_a_result_and_is_not_run_again(tmp_path):
    class BlamesOrders(MeteredPlaybook):
        async def _agenerate(self, messages, *args, **kwargs):
            result = await super()._agenerate(messages, *args, **kwargs)
            message = result.generations[0].message
            calls = [
                {**call, "args": {**call["args"], "root_cause_service": "orders"}}
                if call["name"] == "submit_diagnosis"
                else call
                for call in message.tool_calls
            ]
            wrong = message.model_copy(update={"tool_calls": calls})
            return ChatResult(generations=[ChatGeneration(message=wrong)])

    store = new_store(tmp_path / "run", ids=IDS[:1])
    report = await run(store, BlamesOrders())
    assert report["summary"]["root_cause_accuracy"] == 0.0
    assert report["summary"]["partial"] is False

    await run(RunStore.open(store.path), MeteredPlaybook())
    assert len(store.records()) == 1


async def test_an_error_that_keeps_coming_back_counts_as_a_failure_after_three_tries(tmp_path):
    store = new_store(tmp_path / "run", ids=IDS[:1])
    for _ in range(MAX_TRIES):
        report = await run(RunStore.open(store.path), MeteredPlaybook(fail_calls=frozenset({2})))
    assert len(store.records()) == MAX_TRIES
    assert report["summary"]["partial"] is False
    assert report["summary"]["scenarios"] == 1
    assert report["summary"]["root_cause_accuracy"] == 0.0
    assert report["results"][0]["counted"] is True

    await run(RunStore.open(store.path), MeteredPlaybook())
    assert len(store.records()) == MAX_TRIES  # given up: not run a fourth time


async def test_a_rate_limit_stops_the_run_without_using_up_a_try(tmp_path):
    store = new_store(tmp_path / "run")
    # A 429 that outlasted the client's retries, in the second scenario's second turn.
    model = MeteredPlaybook(fail_calls=frozenset({6}), failure=ProviderError(429))
    await run(store, model)
    assert [r["scenario"] for r in store.records()] == IDS[:2]
    assert store.records()[1]["error_kind"] == "rate_limit"
    assert last_stop(store)["reason"] == "rate_limited"
    assert last_stop(store)["remaining"] == 2  # the rate-limited one and the one never started

    # Rate limits on every later day would never use up the scenario's tries.
    for _ in range(MAX_TRIES):
        limited = MeteredPlaybook(fail_calls=frozenset({2}), failure=ProviderError(429))
        await run(RunStore.open(store.path), limited)
    assert IDS[1] in {k[0] for k in resolve(store.plan, store.records()).pending}

    report = await run(RunStore.open(store.path), MeteredPlaybook())
    assert report["summary"]["partial"] is False
    assert report["summary"]["errors"] == 0


async def test_a_refusal_of_the_models_own_output_is_its_failure_and_final(tmp_path):
    store = new_store(tmp_path / "run", ids=IDS[:1])
    # Groq answers 400 tool_use_failed when the model writes a tool call that does not parse.
    refused = ProviderError(400, "tool_use_failed")
    report = await run(store, MeteredPlaybook(fail_calls=frozenset({2}), failure=refused))
    [record] = store.records()
    assert record["error_kind"] == "model"
    assert report["summary"]["partial"] is False
    assert report["summary"]["root_cause_accuracy"] == 0.0

    await run(RunStore.open(store.path), MeteredPlaybook())
    assert len(store.records()) == 1


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (ProviderError(429), "rate_limit"),
        (ProviderError(401), "provider"),
        (ProviderError(404), "provider"),
        (ProviderError(400, "tool_use_failed"), "model"),
        (ProviderError(400, "context_length_exceeded"), "model"),
        (ProviderError(400, "invalid_request_error"), "error"),
        (ProviderError(503), "error"),
        (ExceptionGroup("unhandled errors in a TaskGroup", [ProviderError(429)]), "rate_limit"),
        (TimeoutError("read timed out"), "error"),
    ],
)
def test_error_kinds(error, kind):
    assert error_kind(error) == kind


async def test_ctrl_c_mid_scenario_loses_only_the_scenario_in_flight(tmp_path):
    store = new_store(tmp_path / "run")
    model = MeteredPlaybook(hang_on=6)  # the second scenario's second model call
    task = asyncio.create_task(run(store, model, TokenBudget(max_tokens=100_000)))
    await model.wait_until_hung()
    # Meanwhile the report says a session is at work, and a second invocation is refused.
    assert store.busy()
    assert "- A session is running since" in (store.path / "summary.md").read_text()
    with pytest.raises(RunDirError, match="another opspilot-eval is running"):
        await run(RunStore.open(store.path), MeteredPlaybook())
    task.cancel()  # what asyncio.run does to the main task on Ctrl-C
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not store.busy()

    assert keys(store) == [(IDS[0], 0)]
    stop = last_stop(store)
    assert stop["reason"] == "interrupted"
    assert stop["in_flight"] == f"{IDS[1]}#0"
    # The tokens the scenario in flight had used count against this session's budget.
    assert stop["tokens_used"] == TOKENS_PER_SCENARIO + TOKENS_PER_CALL
    partial = json.loads((store.path / "results.json").read_text())
    assert partial["summary"]["partial"] is True
    assert partial["summary"]["coverage"]["counted_runs"] == 1

    report = await run(RunStore.open(store.path), MeteredPlaybook())
    assert keys(store) == [(i, 0) for i in IDS]
    assert report["summary"]["scenarios"] == 3
    assert report["summary"]["partial"] is False


INTERRUPTED_RUN = """
import signal
import sys

from tests.evals.support import MeteredPlaybook
from opspilot_evals import cli


class CtrlC(MeteredPlaybook):
    async def _agenerate(self, messages, *args, **kwargs):
        if self.calls == 5:  # the second scenario's second model call
            signal.raise_signal(signal.SIGINT)
        return await super()._agenerate(messages, *args, **kwargs)


cli.build_model = lambda spec, **kwargs: CtrlC(hang_on=6)
cli.main(sys.argv[1:])
"""


def test_a_real_ctrl_c_keeps_finished_runs_and_says_how_to_resume(tmp_path):
    out = tmp_path / "run"
    args = ["--model", "fake:playbook", "--only", ",".join(IDS), "--out-dir", str(out)]
    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(INTERRUPTED_RUN), *args],
        cwd=REPO,
        env={**os.environ, "PYTHONPATH": str(REPO)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 130, done.stderr
    assert f"continue with: opspilot-eval --resume {out}" in done.stderr
    store = RunStore.open(out)
    assert keys(store) == [(IDS[0], 0)]
    assert last_stop(store)["reason"] == "interrupted"
    assert last_stop(store)["in_flight"] == f"{IDS[1]}#0"
