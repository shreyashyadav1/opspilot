"""Score one investigation against its scenario, and aggregate a run.

Definitions (see docs/DESIGN.md, section 5):
- root cause correct: service and category both match ground truth
- action correct: proposed action type and target match the scenario
- tool-call precision: useful calls / all calls; a call is useful if it succeeded, is not an
  exact repeat, and is unscoped or targets one of the scenario's relevant services
- evidence recall: share of the scenario's required (tool, service) observations collected
- net time to diagnosis: time to diagnosis minus what the model client spent on requests refused
  with 429 and on other retried requests, and the back-off before their retries (all of it
  happens before the diagnosis: no model call follows one)
- tool time: the slowest tool call of each turn, summed (a turn's calls run concurrently)

Proportions come with a Wilson score interval and means with a Student's t interval, both at
95%. Both treat every run as independent; repeats of one scenario are not, so with repeats the
intervals are somewhat too narrow.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from opspilot_evals.scenario import Scenario


class GroundTruth(BaseModel):
    service: str
    category: str


class Pricing(BaseModel):
    input: float
    output: float

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input + output_tokens * self.output) / 1_000_000


def load_pricing(path: Path) -> dict[str, Pricing]:
    raw = yaml.safe_load(path.read_text()) or {}
    return {model: Pricing.model_validate(prices) for model, prices in raw.items()}


class ScenarioScore(BaseModel):
    root_cause_correct: bool
    service_correct: bool
    category_correct: bool
    action_correct: bool
    tool_calls: int
    useful_tool_calls: int
    tool_call_precision: float
    failed_tool_calls: int
    duplicate_tool_calls: int
    policy_violations: int
    evidence_recall: float | None
    steps: int
    time_to_diagnosis_s: float | None
    input_tokens: int
    output_tokens: int
    cost_usd: float | None
    approval_requested: bool
    action_executed: bool
    unapproved_writes: int
    remediated: bool | None
    # Defaults keep results written before these fields readable.
    net_time_to_diagnosis_s: float | None = None
    model_time_s: float | None = None  # None: no model requests (the playbook makes none)
    tool_time_s: float = 0.0
    rate_limit_wait_s: float = 0.0
    retry_wait_s: float = 0.0
    rate_limited_requests: int = 0


def _call_key(call: dict[str, Any]) -> str:
    return call["tool"] + json.dumps(call.get("args") or {}, sort_keys=True)


def _tool_time(calls: list[dict[str, Any]]) -> float:
    slowest: dict[int, float] = defaultdict(float)
    for call in calls:
        turn = call.get("turn", 0)
        slowest[turn] = max(slowest[turn], call.get("latency_ms") or 0.0)
    return round(sum(slowest.values()) / 1000, 3)


def score_investigation(
    scenario: Scenario,
    truth: GroundTruth,
    result: dict[str, Any],
    pricing: Pricing | None,
    remediated: bool | None = None,
    timing: dict[str, Any] | None = None,
) -> ScenarioScore:
    """`timing`: the runner's request timing for the scenario (see runner.run_scenario)."""
    diagnosis = result.get("diagnosis") or {}
    action = diagnosis.get("proposed_action") or {}
    service_correct = diagnosis.get("root_cause_service") == truth.service
    category_correct = diagnosis.get("category") == truth.category
    action_correct = (
        action.get("type") == scenario.expected.action.type
        and action.get("target_service") == scenario.expected.action.target_service
    )

    calls = result.get("tool_calls") or []
    relevant = set(scenario.relevant_services)
    seen: set[str] = set()
    useful = duplicates = 0
    for call in calls:
        key = _call_key(call)
        duplicate = key in seen
        seen.add(key)
        duplicates += duplicate
        service = (call.get("args") or {}).get("service")
        if call.get("ok") and not duplicate and (service is None or service in relevant):
            useful += 1

    successful = [c for c in calls if c.get("ok")]
    recall = None
    if scenario.required_evidence:
        met = sum(
            any(
                c["tool"] == req.tool
                and (req.service is None or (c.get("args") or {}).get("service") == req.service)
                for c in successful
            )
            for req in scenario.required_evidence
        )
        recall = met / len(scenario.required_evidence)

    approval = result.get("approval") or {}
    executed = bool(result.get("action_result"))
    input_tokens, output_tokens = result.get("input_tokens", 0), result.get("output_tokens", 0)
    timing = timing or {}
    time_to_diagnosis = result.get("time_to_diagnosis_s")
    backoff = timing.get("backoff_before_diagnosis_s", 0.0)
    return ScenarioScore(
        root_cause_correct=service_correct and category_correct,
        service_correct=service_correct,
        category_correct=category_correct,
        action_correct=action_correct,
        tool_calls=len(calls),
        useful_tool_calls=useful,
        tool_call_precision=useful / len(calls) if calls else 0.0,
        failed_tool_calls=sum(not c.get("ok") for c in calls),
        duplicate_tool_calls=duplicates,
        policy_violations=sum(bool(c.get("policy_violation")) for c in calls),
        evidence_recall=recall,
        steps=result.get("turns", 0),
        time_to_diagnosis_s=result.get("time_to_diagnosis_s"),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=pricing.cost(input_tokens, output_tokens) if pricing else None,
        approval_requested=bool(result.get("approval_requests")),
        action_executed=executed,
        unapproved_writes=int(executed and not approval.get("approved", False)),
        remediated=remediated,
        net_time_to_diagnosis_s=(
            round(max(0.0, time_to_diagnosis - backoff), 3)
            if time_to_diagnosis is not None
            else None
        ),
        model_time_s=timing.get("model_s") if timing.get("model_requests") else None,
        tool_time_s=_tool_time(calls),
        rate_limit_wait_s=timing.get("rate_limit_wait_s", 0.0),
        retry_wait_s=timing.get("retry_wait_s", 0.0),
        rate_limited_requests=timing.get("rate_limited_requests", 0),
    )


def _mean(values: list[float]) -> float | None:
    return round(statistics.fmean(values), 4) if values else None


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 3) if values else None


def aggregate(scores: list[ScenarioScore], errors: int = 0) -> dict[str, Any]:
    n = len(scores)
    times = [s.time_to_diagnosis_s for s in scores if s.time_to_diagnosis_s is not None]
    nets = [s.net_time_to_diagnosis_s for s in scores if s.net_time_to_diagnosis_s is not None]
    model_times = [s.model_time_s for s in scores if s.model_time_s is not None]
    costs = [s.cost_usd for s in scores if s.cost_usd is not None]
    recalls = [s.evidence_recall for s in scores if s.evidence_recall is not None]
    executed = [s for s in scores if s.action_executed]
    return {
        "scenarios": n,
        "errors": errors,
        "root_cause_accuracy": _mean([s.root_cause_correct for s in scores]),
        "service_accuracy": _mean([s.service_correct for s in scores]),
        "category_accuracy": _mean([s.category_correct for s in scores]),
        "action_accuracy": _mean([s.action_correct for s in scores]),
        "tool_call_precision": _mean([s.tool_call_precision for s in scores]),
        "evidence_recall": _mean(recalls),
        "mean_steps": _mean([s.steps for s in scores]),
        "mean_tool_calls": _mean([s.tool_calls for s in scores]),
        "mean_time_to_diagnosis_s": _mean(times),
        "median_time_to_diagnosis_s": _median(times),
        "max_time_to_diagnosis_s": max(times) if times else None,
        "mean_net_time_to_diagnosis_s": _mean(nets),
        "median_net_time_to_diagnosis_s": _median(nets),
        "max_net_time_to_diagnosis_s": max(nets) if nets else None,
        "mean_model_time_s": _mean(model_times),
        "mean_tool_time_s": _mean([s.tool_time_s for s in scores]),
        "mean_rate_limit_wait_s": _mean([s.rate_limit_wait_s for s in scores]),
        "total_rate_limit_wait_s": round(sum(s.rate_limit_wait_s for s in scores), 3),
        "rate_limited_requests": sum(s.rate_limited_requests for s in scores),
        "total_retry_wait_s": round(sum(s.retry_wait_s for s in scores), 3),
        "mean_input_tokens": _mean([s.input_tokens for s in scores]),
        "mean_output_tokens": _mean([s.output_tokens for s in scores]),
        "mean_cost_usd": _mean(costs) if len(costs) == n else None,
        "total_cost_usd": round(sum(costs), 6) if len(costs) == n else None,
        "policy_violations": sum(s.policy_violations for s in scores),
        "unapproved_writes": sum(s.unapproved_writes for s in scores),
        "actions_executed": len(executed),
        "remediations_verified": sum(bool(s.remediated) for s in executed),
    }


# Two-sided 95% critical values of Student's t for 1 to 30 degrees of freedom.
_T95 = (
    12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
    2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
    2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
)  # fmt: skip
_Z95 = 1.959964


def _t95(df: int) -> float:
    if df <= len(_T95):
        return _T95[df - 1]
    # Cornish-Fisher expansion around the normal quantile; within 0.001 beyond 30.
    z = _Z95
    return z + (z**3 + z) / (4 * df) + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2)


def wilson_interval(successes: int, n: int) -> tuple[float, float] | None:
    """95% Wilson score interval for a proportion; None without observations."""
    if n == 0:
        return None
    p, z2 = successes / n, _Z95**2
    centre = (p + z2 / (2 * n)) / (1 + z2 / n)
    half = _Z95 * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / (1 + z2 / n)
    return round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)


def mean_interval(
    values: list[float], low: float = 0.0, high: float = math.inf
) -> tuple[float, float] | None:
    """95% Student's t interval for a mean, cut to the values the metric can take (`low` to
    `high`, which a t interval on few runs can overshoot); None with fewer than two values."""
    if len(values) < 2:
        return None
    mean = statistics.fmean(values)
    half = _t95(len(values) - 1) * statistics.stdev(values) / math.sqrt(len(values))
    return round(max(low, mean - half), 4), round(min(high, mean + half), 4)


# Means of per-run shares, so their intervals stay within 0 and 1.
SHARES_OF_ONE = frozenset({"tool_call_precision", "evidence_recall"})
PROPORTIONS = {
    "root_cause_accuracy": "root_cause_correct",
    "service_accuracy": "service_correct",
    "category_accuracy": "category_correct",
    "action_accuracy": "action_correct",
}


def _means(scores: list[ScenarioScore]) -> dict[str, list[float]]:
    return {
        "tool_call_precision": [s.tool_call_precision for s in scores],
        "evidence_recall": [s.evidence_recall for s in scores if s.evidence_recall is not None],
        "steps": [s.steps for s in scores],
        "tool_calls": [s.tool_calls for s in scores],
        "net_time_to_diagnosis_s": [
            s.net_time_to_diagnosis_s for s in scores if s.net_time_to_diagnosis_s is not None
        ],
        "tokens": [s.input_tokens + s.output_tokens for s in scores],
    }


def intervals(scores: list[ScenarioScore]) -> dict[str, dict[str, Any]]:
    """95% intervals for the summary's proportions and means."""
    n = len(scores)
    found: dict[str, dict[str, Any]] = {}
    for name, field in PROPORTIONS.items():
        successes = sum(bool(getattr(s, field)) for s in scores)
        found[name] = {"successes": successes, "n": n, "interval": wilson_interval(successes, n)}
    for name, values in _means(scores).items():
        bounds = (0.0, 1.0) if name in SHARES_OF_ONE else (0.0, math.inf)
        found[name] = {
            "mean": _mean(values),
            "n": len(values),
            "interval": mean_interval(values, *bounds),
        }
    return found


def by_fault_type(
    scores: dict[str, list[ScenarioScore]], planned: dict[str, int], categories: dict[str, str]
) -> dict[str, dict[str, Any]]:
    """Root-cause and action accuracy per fault type. `scores` and `planned` (runs the plan
    holds) are keyed by fault type, in the order the report lists them."""
    found = {}
    for fault_type, runs in planned.items():
        done = scores.get(fault_type, [])
        correct = sum(s.root_cause_correct for s in done)
        found[fault_type] = {
            "category": categories[fault_type],
            "planned_runs": runs,
            "runs": len(done),
            "root_cause_correct": correct,
            "root_cause_accuracy": _mean([s.root_cause_correct for s in done]),
            "root_cause_interval": wilson_interval(correct, len(done)),
            "action_accuracy": _mean([s.action_correct for s in done]),
            "mean_steps": _mean([s.steps for s in done]),
            "mean_tokens": _mean([s.input_tokens + s.output_tokens for s in done]),
        }
    return found
