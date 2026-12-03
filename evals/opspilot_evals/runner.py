"""Run scenarios through an environment and score every investigation.

`run_benchmark` appends each scenario run to a run directory (journal.RunStore) the moment it
finishes and only runs what the directory does not hold yet. A run can therefore stop at a token
budget, a rate limit or Ctrl-C and be resumed later; journal.py describes what counts and what is
tried again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from opentelemetry import trace

from opspilot_agent.graph import AgentConfig
from opspilot_agent.llm.http_timing import record_requests
from opspilot_agent.mcp_client import mcp_toolset
from opspilot_agent.prompts import alert_message
from opspilot_agent.runner import ApprovalHandler, run_investigation
from opspilot_evals.budget import TokenBudget
from opspilot_evals.environments import Environment
from opspilot_evals.journal import (
    Key,
    RunPlan,
    RunStore,
    key_name,
    now,
    resolve,
)
from opspilot_evals.report import build_report, entry_tokens, write_report
from opspilot_evals.scenario import FAULT_CATEGORY, Scenario
from opspilot_evals.scoring import GroundTruth, Pricing, score_investigation
from opspilot_observability.tracing import subprocess_env

log = logging.getLogger(__name__)

# Codes with which a provider refuses what the model itself produced: a tool call or JSON that
# does not parse (Groq's tool_use_failed and json_validate_failed), or a context the agent let
# outgrow the model. Scored as the model's failure, not tried again.
MODEL_ERROR_CODES = frozenset(
    {"tool_use_failed", "json_validate_failed", "context_length_exceeded"}
)
TIMING_FIELDS = (
    "model_requests",
    "rate_limited_requests",
    "model_s",
    "rate_limit_wait_s",
    "retry_wait_s",
)


def git_commit() -> str:
    """The checked-out commit, with -dirty when tracked files have uncommitted changes."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
        )
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return out.stdout.strip() + ("-dirty" if status.stdout.strip() else "")


def _leaf_exceptions(exc: BaseException) -> Iterator[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            yield from _leaf_exceptions(inner)
    else:
        yield exc


def describe_error(exc: BaseException) -> str:
    """Name the errors that actually failed, not the task group that wrapped them.

    The MCP stdio session runs inside an anyio task group, so a model error such as a rate limit
    surfaces as "ExceptionGroup: unhandled errors in a TaskGroup", which says nothing about the
    cause on its own.
    """
    return "; ".join(f"{type(e).__name__}: {e}" for e in _leaf_exceptions(exc))[:500]


def error_kind(exc: BaseException) -> str:
    """How a run treats an error that ended a scenario:

    - "rate_limit": still refused with 429 after the model client's own retries, so the run
      stops (the next scenario would be refused too; usually a spent daily quota);
    - "provider": the provider refused the key, the permission or the model name (401, 403,
      404), so the run stops;
    - "model": the provider refused the model's own output (MODEL_ERROR_CODES), scored as a
      failed investigation;
    - "error": anything else (a timeout, a 5xx, a tool server or setup failure), tried again on
      resume.
    """
    kinds = set()
    for leaf in _leaf_exceptions(exc):
        status = getattr(leaf, "status_code", None)
        if status == 429:
            kinds.add("rate_limit")
        elif status in (401, 403, 404):
            kinds.add("provider")
        elif status == 400 and getattr(leaf, "code", None) in MODEL_ERROR_CODES:
            kinds.add("model")
    return next((kind for kind in ("rate_limit", "provider", "model") if kind in kinds), "error")


def interrupted(exc: BaseException) -> bool:
    return any(
        isinstance(e, KeyboardInterrupt | asyncio.CancelledError) for e in _leaf_exceptions(exc)
    )


async def run_scenario(
    scenario: Scenario,
    environment: Environment,
    model: BaseChatModel,
    approval: ApprovalHandler,
    pricing: Pricing | None,
    config: AgentConfig,
    *,
    start_retries: int = 1,
    retry_delay_s: float = 30.0,
    on_tokens: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """`on_tokens` is told the tokens of every model call as it returns, failed attempts
    included, so a budget can count what an interrupted scenario used."""
    expected = f"{scenario.expected.root_cause_service} / {scenario.expected.category}"
    try:
        prepared = await environment.prepare(scenario)
    except (KeyboardInterrupt, asyncio.CancelledError):
        with contextlib.suppress(Exception):
            await environment.cleanup()  # a fault may already be injected
        raise
    except Exception as exc:  # a scenario that cannot be set up must not discard the others
        log.exception("scenario %s could not be prepared", scenario.id)
        try:
            await environment.cleanup()
        except Exception:
            log.exception("cleanup after %s failed", scenario.id)
        truth = GroundTruth(
            service=scenario.fault.target, category=FAULT_CATEGORY[scenario.fault.type].value
        )
        score = score_investigation(scenario, truth, {}, pricing)
        return {
            "scenario": scenario.id,
            "expected": expected,
            "ground_truth": truth.model_dump(),
            "error": f"setup failed: {describe_error(exc)}",
            "error_kind": "error",
            "attempts": 0,
            "retried_errors": [],
            "tokens": 0,
            "timing": {},
            "score": score.model_dump(),
            "investigation": {},
        }
    alert = alert_message(
        scenario.alert.title,
        scenario.alert.service,
        scenario.alert.details,
        started_minutes_ago=prepared.started_minutes_ago,
    )
    error = kind = None
    retried_errors: list[str] = []
    investigation: dict[str, Any] = {}
    tracer = trace.get_tracer("opspilot.eval")
    tokens = attempt = 0
    # Summed over attempts; the back-off of the attempt that counts is what its time to
    # diagnosis includes.
    timing: dict[str, Any] = dict.fromkeys(TIMING_FIELDS, 0)
    backoff = waited = 0.0
    try:
        while True:
            attempt += 1
            # Set by the first graph step. Until then the agent has made no tool calls, so the
            # scenario's environment is untouched and the attempt can be repeated as if it never
            # ran.
            started = False

            def on_event(node: str, values: dict[str, Any]) -> None:
                nonlocal started, tokens
                started = True
                if node == "investigate":
                    spent = sum(
                        int(u.get("input_tokens", 0)) + int(u.get("output_tokens", 0))
                        for u in values.get("usage") or []
                    )
                    tokens += spent
                    if on_tokens is not None and spent:
                        on_tokens(spent)

            with record_requests() as requests:
                try:
                    attributes = {"opspilot.scenario": scenario.id, "opspilot.attempt": attempt}
                    with tracer.start_as_current_span("investigation", attributes=attributes):
                        prepared.connection["env"].update(subprocess_env())
                        async with mcp_toolset(prepared.connection) as tools:
                            result = await run_investigation(
                                alert, model, tools, approval, config=config, on_event=on_event
                            )
                    investigation = result.to_dict()
                except Exception as exc:  # one failing scenario must not abort the whole run
                    log.exception("scenario %s failed (attempt %d)", scenario.id, attempt)
                    error, kind = describe_error(exc), error_kind(exc)
            spent = requests.summary()
            for name in timing:
                timing[name] += spent[name]
            backoff = spent["rate_limit_wait_s"] + spent["retry_wait_s"]
            if error is not None and not started and len(retried_errors) < start_retries:
                # Failed before the first step: a tool server that didn't start or a model call
                # refused outright (rate limit, timeout). Recorded, then tried once more.
                retried_errors.append(error)
                error = kind = None
                await asyncio.sleep(retry_delay_s)
                waited += retry_delay_s
                continue
            break
        remediated = await environment.remediated(scenario, prepared, investigation)
    except BaseException:
        # Interrupted (Ctrl-C) or broken: leave the system as a finished scenario would.
        with contextlib.suppress(Exception):
            await environment.cleanup()
        raise
    await environment.cleanup()
    timing = {name: round(value, 3) for name, value in timing.items()}
    timing |= {"backoff_before_diagnosis_s": round(backoff, 3), "start_retry_wait_s": waited}
    score = score_investigation(
        scenario, prepared.ground_truth, investigation, pricing, remediated, timing
    )
    return {
        "scenario": scenario.id,
        "expected": expected,
        "ground_truth": prepared.ground_truth.model_dump(),
        "error": error,
        "error_kind": kind,
        "attempts": attempt,
        "retried_errors": retried_errors,
        "tokens": tokens,
        "timing": timing,
        "score": score.model_dump(),
        "investigation": investigation,
    }


def new_run_id() -> str:
    """Also names sessions: when it started, plus a random suffix."""
    return f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"


def _stop_after(record: dict[str, Any]) -> dict[str, Any] | None:
    """Why the run cannot go on after this record, if it cannot."""
    if record["error_kind"] == "rate_limit":
        return {
            "reason": "rate_limited",
            "detail": "the provider still refused with 429 after the model client's retries "
            f"(often a spent daily quota): {record['error']}",
        }
    if record["error_kind"] == "provider":
        return {
            "reason": "provider_refused",
            "detail": f"the provider refused the key, permission or model: {record['error']}",
        }
    return None


def _budget_stop(budget: TokenBudget, key: Key) -> dict[str, Any]:
    estimate, basis = budget.estimate()
    return {
        "reason": "token_budget",
        "detail": f"{key_name(key)} would need about {estimate:,} tokens ({basis}); "
        f"{budget.left:,} of the {budget.max_tokens:,} token budget are left",
    }


async def run_benchmark(
    scenarios: list[Scenario],
    environment: Environment,
    model: BaseChatModel,
    model_spec: str,
    approval: ApprovalHandler,
    approval_name: str,
    pricing: Pricing | None,
    repeats: int = 1,
    config: AgentConfig | None = None,
    start_retries: int = 1,
    retry_delay_s: float = 30.0,
    skipped: dict[str, str] | None = None,
    *,
    store: RunStore | None = None,
    budget: TokenBudget | None = None,
) -> dict[str, Any]:
    """Run every scenario `repeats` times and return the report (what results.json holds).

    `skipped`: scenarios left out because they cannot run in this environment, with why.
    `store`: the run directory. Each finished scenario run is appended to it, and only what it
    does not hold yet is run; its plan then decides the scenarios and repeats. Without one, the
    run lives in a temporary directory and only the report is kept.
    `budget`: stop before a scenario run that would take this invocation past its tokens.
    """
    config = config or AgentConfig()
    if store is None:
        plan = RunPlan.create(
            scenarios,
            run_id=new_run_id(),
            environment=environment.name,
            model=model_spec,
            approval=approval_name,
            max_turns=config.max_turns,
            repeats=repeats,
            skipped=skipped,
        )
        with tempfile.TemporaryDirectory(prefix="opspilot-run-") as directory:
            return await run_benchmark(
                scenarios,
                environment,
                model,
                model_spec,
                approval,
                approval_name,
                pricing,
                config=config,
                start_retries=start_retries,
                retry_delay_s=retry_delay_s,
                store=RunStore.create(Path(directory), plan),
                budget=budget,
            )

    plan, budget = store.plan, budget or TokenBudget()
    by_id = {s.id: s for s in scenarios}
    if missing := [p.id for p in plan.scenarios if p.id not in by_id]:
        raise ValueError(f"no definition for planned scenarios: {', '.join(missing)}")
    fault_types = {p.id: p.fault_type for p in plan.scenarios}
    session, commit = new_run_id(), git_commit()
    with store.exclusive():
        resolution = resolve(plan, store.records())
        for entry in resolution.counted:
            if entry.get("error") is None:
                budget.observe(entry_tokens(entry))
        store.log_session(
            {
                "event": "start",
                "session": session,
                "at": now(),
                "commit": commit,
                "max_tokens": budget.max_tokens,
                "scenario_tokens": budget.scenario_tokens,
                "start_retries": start_retries,
            }
        )
        stop: dict[str, Any] = {}
        in_flight: Key | None = None
        ran = 0
        try:
            for key in resolution.pending:
                if not budget.fits_next():
                    stop = _budget_stop(budget, key)
                    break
                in_flight = key
                log.info("Running %s, repeat %d", key[0], key[1] + 1)
                started_at = now()
                record = await run_scenario(
                    by_id[key[0]],
                    environment,
                    model,
                    approval,
                    pricing,
                    config,
                    start_retries=start_retries,
                    retry_delay_s=retry_delay_s,
                    on_tokens=budget.spend,
                )
                record = {
                    "scenario": key[0],
                    "repeat": key[1],
                    "fault_type": fault_types[key[0]],
                    **record,
                    "session": session,
                    "commit": commit,
                    "started_at": started_at,
                    "finished_at": now(),
                }
                store.append_record(record)
                in_flight, ran = None, ran + 1
                if record["error"] is None:
                    budget.observe(record["tokens"])
                write_report(
                    build_report(plan, store.records(), store.sessions(), running=True),
                    store.path,
                )
                if (cannot_go_on := _stop_after(record)) is not None:
                    stop = cannot_go_on
                    break
        except BaseException as exc:
            if interrupted(exc):
                stop = {"reason": "interrupted", "detail": "stopped by Ctrl-C or a cancellation"}
            else:
                stop = {"reason": "crashed", "detail": describe_error(exc)}
            raise
        finally:
            left = resolve(plan, store.records()).pending
            if not stop:
                stop = (
                    {"reason": "complete", "detail": "every scenario run has a result"}
                    if not left
                    else {
                        "reason": "errors_left",
                        "detail": f"{len(left)} scenario runs ended in an error and are tried "
                        "again on resume",
                    }
                )
            store.log_session(
                {
                    "event": "stop",
                    "session": session,
                    "at": now(),
                    **stop,
                    **budget.describe(),
                    "in_flight": key_name(in_flight) if in_flight else None,
                    "ran": ran,
                    "remaining": len(left),
                    "next": key_name(left[0]) if left else None,
                }
            )
            report = build_report(plan, store.records(), store.sessions())
            write_report(report, store.path)
    return report


def default_out_dir(root: Path, plan: RunPlan) -> Path:
    model = plan.model.replace(":", "-").replace("/", "-")
    return root / f"{plan.run_id}-{plan.environment}-{model}"
