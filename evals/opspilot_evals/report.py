"""Build a run's report from its run directory, and write it as JSON (everything) and Markdown.

The report covers what the run directory holds so far. Until every scenario run of the plan has
a result that counts, it is marked partial and says how much is covered and what is left.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter
from pathlib import Path
from typing import Any

from opspilot_evals.journal import MAX_TRIES, RunPlan, resolve, session_summaries, write_atomic
from opspilot_evals.scoring import ScenarioScore, aggregate, by_fault_type, intervals


def entry_tokens(entry: dict[str, Any]) -> int:
    """Tokens a scenario run used, failed attempts included."""
    if "tokens" in entry:
        return int(entry["tokens"])
    score = entry.get("score") or {}
    return int(score.get("input_tokens", 0)) + int(score.get("output_tokens", 0))


def build_report(
    plan: RunPlan,
    records: list[dict[str, Any]],
    session_events: list[dict[str, Any]],
    running: bool = False,
) -> dict[str, Any]:
    """`running`: an invocation is still working on the run (see session_summaries)."""
    resolution = resolve(plan, records)
    counted = resolution.counted
    scores = [ScenarioScore.model_validate(e["score"]) for e in counted]
    sessions = session_summaries(session_events, running)
    planned = len(plan.keys())
    completed = [entry_tokens(e) for e in counted if e.get("error") is None]
    per_run = statistics.fmean(completed) if completed else None
    remaining = planned - len(counted)
    coverage = {
        "planned_runs": planned,
        "counted_runs": len(counted),
        "scenarios": len(plan.scenarios),
        "scenarios_covered": len({e["scenario"] for e in counted}),
        "repeats": plan.repeats,
        "awaiting_retry": len(resolution.entries) - len(counted),
        "not_started": planned - len(resolution.entries),
        "remaining_runs": remaining,
        "tokens_per_run": round(per_run) if per_run is not None else None,
        "remaining_tokens_estimate": round(per_run * remaining) if per_run is not None else None,
        "duplicates_ignored": resolution.duplicates,
        "outside_plan": resolution.outside_plan,
    }
    fault_type_of = {p.id: p.fault_type for p in plan.scenarios}
    grouped: dict[str, list[ScenarioScore]] = {}
    for entry, score in zip(counted, scores, strict=True):
        grouped.setdefault(fault_type_of[entry["scenario"]], []).append(score)
    planned_by_type = Counter(p.fault_type for p in plan.scenarios)
    commits = Counter(str(e.get("commit", "unknown")) for e in counted)
    last_commit = next((s["commit"] for s in reversed(sessions) if s.get("commit")), "unknown")
    summary = {
        **aggregate(scores, errors=sum(e.get("error") is not None for e in resolution.entries)),
        "retried": sum(e.get("attempts", 1) > 1 for e in counted),
        "rerun_after_error": sum(bool(e["earlier_errors"]) for e in counted),
        "partial": remaining > 0,
        "coverage": coverage,
        "intervals": intervals(scores),
        "by_fault_type": by_fault_type(
            grouped,
            {t: n * plan.repeats for t, n in planned_by_type.items()},
            {p.fault_type: p.category for p in plan.scenarios},
        ),
    }
    stops = [s for s in sessions if s.get("stopped_at")]
    return {
        "run": {
            "run_id": plan.run_id,
            "started_at": (sessions[0].get("started_at") if sessions else None) or plan.created_at,
            "finished_at": stops[-1]["stopped_at"] if stops else None,
            "environment": plan.environment,
            "model": plan.model,
            "approval": plan.approval,
            "repeats": plan.repeats,
            "max_turns": plan.max_turns,
            "start_retries": sessions[-1].get("start_retries") if sessions else None,
            "commit": ", ".join(commits) if commits else last_commit,
            "commits": dict(commits),
            "skipped": plan.skipped,
            "status": "partial" if remaining else "complete",
            "sessions": sessions,
            "merged_from": plan.merged_from,
        },
        "summary": summary,
        "results": resolution.entries,
    }


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.0f}%"


def _num(value: float | None, digits: int = 1) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def _cost(value: float | None) -> str:
    return "n/a" if value is None else f"${value:.4f}"


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _share(found: dict[str, Any] | None) -> str:
    """75% (9 of 12), from an interval entry of the summary."""
    if not found or not found["n"]:
        return "n/a"
    return f"{found['successes'] / found['n'] * 100:.0f}% ({found['successes']} of {found['n']})"


def _range(interval: list[float] | tuple[float, float] | None, digits: int | None = None) -> str:
    """A 95% interval: a share in percent, or a mean with `digits` decimals."""
    if not interval:
        return "n/a"
    low, high = interval
    if digits is None:
        return f"{low * 100:.0f}% to {high * 100:.0f}%"
    return f"{low:.{digits}f} to {high:.{digits}f}"


def _days(tokens: int | None, per_day: int | None) -> str:
    if not tokens or not per_day:
        return ""
    return f", about {math.ceil(tokens / per_day)} more days at {per_day:,} tokens a day"


def _waiting(summary: dict[str, Any]) -> str:
    waiting = (summary.get("coverage") or {}).get("awaiting_retry")
    return f" ({waiting} waiting for a retry, left out of the metrics)" if waiting else ""


def _banner(summary: dict[str, Any]) -> list[str]:
    coverage = summary.get("coverage")
    if not coverage:
        return []
    scope = f"{coverage['scenarios_covered']} of {coverage['scenarios']} scenarios" + (
        f", {coverage['repeats']} repeats each" if coverage["repeats"] > 1 else ""
    )
    if summary.get("partial"):
        return [
            f"**Partial run: {coverage['counted_runs']} of {coverage['planned_runs']} scenario "
            f"runs ({scope}). Every number below will change as the run continues.**",
            "",
        ]
    return [f"Complete: all {coverage['planned_runs']} scenario runs ({scope}).", ""]


def _progress(run: dict[str, Any]) -> list[str]:
    meta, summary = run["run"], run["summary"]
    coverage = summary.get("coverage")
    if not coverage:
        return []
    lines = []
    sessions = meta.get("sessions") or []
    if len(sessions) > 1:
        lines.append(
            f"- Sessions: {len(sessions)}, from {sessions[0].get('started_at')} to "
            f"{sessions[-1].get('stopped_at') or sessions[-1].get('started_at')}"
        )
    if len(meta.get("commits") or {}) > 1:
        lines.append(
            "- **These results come from more than one commit**: "
            + ", ".join(f"`{c}` ({n} runs)" for c, n in meta["commits"].items())
        )
    if summary.get("partial"):
        last = sessions[-1] if sessions else {}
        if last.get("reason") == "running":
            lines.append(f"- A session is running since {last.get('started_at')}")
        elif last.get("reason"):
            lines.append(f"- Last session stopped ({last['reason']}): {last.get('detail')}")
        elif last:
            lines.append("- The last session has no stop record: it was killed or crashed")
        left = coverage["remaining_runs"]
        tokens = coverage["remaining_tokens_estimate"]
        estimate = (
            f": about {tokens:,} tokens at {coverage['tokens_per_run']:,} per run"
            f"{_days(tokens, last.get('max_tokens'))}"
            if tokens
            else ""
        )
        lines.append(
            f"- Left: {left} scenario runs ({coverage['awaiting_retry']} to be tried again after "
            f"an error){estimate}. Continue with `opspilot-eval --resume <run directory>`."
        )
    if coverage.get("duplicates_ignored"):
        lines.append(
            f"- Ignored {coverage['duplicates_ignored']} later records of scenario runs that "
            "already have a result (each scenario run counts once)"
        )
    return lines


def _metrics(summary: dict[str, Any]) -> list[str]:
    found = summary.get("intervals") or {}

    def mean_range(name: str, digits: int = 1) -> str:
        return _range((found.get(name) or {}).get("interval"), digits)

    def proportion(name: str) -> str:
        return _share(found.get(name)) if name in found else _pct(summary[name])

    def proportion_range(name: str) -> str:
        return _range((found.get(name) or {}).get("interval"))

    return [
        "| Metric | Value | 95% interval |",
        "| --- | --- | --- |",
        "| Root-cause accuracy (service and category) | "
        f"{proportion('root_cause_accuracy')} | {proportion_range('root_cause_accuracy')} |",
        f"| Service accuracy | {proportion('service_accuracy')} | "
        f"{proportion_range('service_accuracy')} |",
        f"| Category accuracy | {proportion('category_accuracy')} | "
        f"{proportion_range('category_accuracy')} |",
        f"| Action accuracy | {proportion('action_accuracy')} | "
        f"{proportion_range('action_accuracy')} |",
        f"| Tool-call precision | {_pct(summary['tool_call_precision'])} | "
        f"{_range((found.get('tool_call_precision') or {}).get('interval'))} |",
        f"| Evidence recall | {_pct(summary['evidence_recall'])} | "
        f"{_range((found.get('evidence_recall') or {}).get('interval'))} |",
        f"| Mean steps (model turns) | {_num(summary['mean_steps'])} | {mean_range('steps')} |",
        f"| Mean tool calls | {_num(summary['mean_tool_calls'])} | {mean_range('tool_calls')} |",
        "| Time to diagnosis without back-off, mean / median / max (s) | "
        f"{_num(summary.get('mean_net_time_to_diagnosis_s'), 2)} / "
        f"{_num(summary.get('median_net_time_to_diagnosis_s'), 2)} / "
        f"{_num(summary.get('max_net_time_to_diagnosis_s'), 2)} | "
        f"{mean_range('net_time_to_diagnosis_s', 2)} (mean) |",
        "| Time to diagnosis, wall clock, mean / median / max (s) | "
        f"{_num(summary['mean_time_to_diagnosis_s'], 2)} / "
        f"{_num(summary['median_time_to_diagnosis_s'], 2)} / "
        f"{_num(summary['max_time_to_diagnosis_s'], 2)} | |",
        "| Waiting on rate limits (429), mean per incident / total (s) | "
        f"{_num(summary.get('mean_rate_limit_wait_s'), 2)} / "
        f"{_num(summary.get('total_rate_limit_wait_s'), 2)} "
        f"({_count(summary.get('rate_limited_requests', 0), 'request')} refused) | |",
        "| Other retry back-off (5xx, timeouts), total (s) | "
        f"{_num(summary.get('total_retry_wait_s'), 2)} | |",
        "| Model time / tool time per incident, mean (s) | "
        f"{_num(summary.get('mean_model_time_s'), 2)} / "
        f"{_num(summary.get('mean_tool_time_s'), 2)} | |",
        f"| Mean tokens per incident (in / out) | {_num(summary['mean_input_tokens'], 0)} / "
        f"{_num(summary['mean_output_tokens'], 0)} | {mean_range('tokens', 0)} (total) |",
        f"| Mean cost per incident | {_cost(summary['mean_cost_usd'])} | |",
        f"| Unapproved writes / policy violations | {summary['unapproved_writes']} / "
        f"{summary['policy_violations']} | |",
        f"| Rollbacks executed / remediation verified | {summary['actions_executed']} / "
        f"{summary['remediations_verified']} | |",
    ]


def _fault_types(summary: dict[str, Any]) -> list[str]:
    rows = summary.get("by_fault_type")
    if not rows:
        return []
    lines = [
        "",
        "## By fault type",
        "",
        "| Fault type | Category | Runs | Root cause | 95% interval | Action | Mean steps | "
        "Mean tokens |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for fault_type, row in rows.items():
        share = {"successes": row["root_cause_correct"], "n": row["runs"]}
        lines.append(
            f"| {fault_type} | {row['category']} | {row['runs']} of {row['planned_runs']} | "
            f"{_share(share)} | {_range(row['root_cause_interval'])} | "
            f"{_pct(row['action_accuracy'])} | {_num(row['mean_steps'])} | "
            f"{_num(row['mean_tokens'], 0)} |"
        )
    return lines


def _sessions(meta: dict[str, Any]) -> list[str]:
    sessions = meta.get("sessions") or []
    if not sessions:
        return []
    lines = [
        "",
        "## Sessions",
        "",
        "| Started | Commit | Runs | Tokens used / budget | Stopped |",
        "| --- | --- | --- | --- | --- |",
    ]
    for s in sessions:
        budget = f"{s['max_tokens']:,}" if s.get("max_tokens") else "none"
        used = f"{s['tokens_used']:,}" if s.get("tokens_used") is not None else "n/a"
        stopped = s.get("reason") or "no stop record (killed or crashed)"
        if stopped == "running":
            stopped = "still running"
        lines.append(
            f"| {s.get('started_at')} | `{s.get('commit')}` | {s.get('ran', 'n/a')} | "
            f"{used} / {budget} | {stopped} |"
        )
    return lines


def render_markdown(run: dict[str, Any]) -> str:
    meta, summary = run["run"], run["summary"]
    lines = [f"# OpsPilot benchmark: {meta['model']} on {meta['environment']}", ""]
    lines += _banner(summary)
    lines += [
        f"- Run: `{meta['run_id']}`, commit `{meta['commit']}`, {meta['started_at']}",
        f"- Scenarios: {summary['scenarios']} (repeats per scenario: {meta['repeats']}), "
        f"errors: {summary['errors']}{_waiting(summary)}, approval policy: {meta['approval']}",
        *_progress(run),
    ]
    if skipped := meta.get("skipped"):
        lines.append(
            f"- Skipped, cannot run in this environment yet ({len(skipped)}): "
            + "; ".join(f"`{scenario}` ({reason})" for scenario, reason in skipped.items())
        )
    if summary.get("retried"):
        lines.append(
            f"- Re-run after failing before the first step: {summary['retried']} "
            "(earlier errors are listed under `retried_errors` in results.json)"
        )
    if summary.get("rerun_after_error"):
        lines.append(
            f"- Tried again on resume after an error: {summary['rerun_after_error']} "
            "(earlier errors are listed under `earlier_errors` in results.json)"
        )
    if meta["environment"] == "simulated" and meta["model"].startswith("fake:"):
        lines.append(
            "- Simulated environment: these numbers check the harness and the baseline, "
            "they are not benchmark results."
        )
    elif meta["environment"] == "simulated":
        lines.append(
            "- Simulated telemetry: the model investigated metrics, logs and deploy history "
            "generated to match each fault, not a running system. Quote these numbers as "
            "results on simulated telemetry."
        )
    if meta["model"].startswith("fake:"):
        lines.append(
            "- fake models make no model calls: tokens and cost below are genuinely zero, "
            "not an unmeasured gap."
        )
    lines += ["", *_metrics(summary)]
    if summary.get("intervals"):
        lines += [
            "",
            "Intervals: Wilson score for shares, Student's t for means. They treat every run as "
            "independent, which repeats of one scenario are not, so with repeats they are "
            "somewhat too narrow.",
        ]
    lines += _fault_types(summary)
    repeats = meta.get("repeats", 1) > 1
    lines += [
        "",
        "## Scenarios",
        "",
        "| Scenario |"
        + (" Repeat |" if repeats else "")
        + " Expected | Diagnosed | Root cause | Action | Tool precision | Steps | Time (s) | "
        "429 wait (s) | Tokens | Cost |",
        "| --- |" + (" --- |" if repeats else "") + " --- | --- | --- | --- | --- | --- | --- | "
        "--- | --- | --- |",
    ]
    for item in run["results"]:
        score, diagnosis = item["score"], item["investigation"].get("diagnosis") or {}
        counted = item.get("counted", True)
        if diagnosis:
            diagnosed = f"{diagnosis['root_cause_service']} / {diagnosis['category']}"
        elif item.get("error") and not counted:
            diagnosed = (
                f"error, tried again on resume (try {item['tries']} of {MAX_TRIES}): "
                f"{item['error']}"
            )
        elif item.get("error"):
            diagnosed = f"error: {item['error']}"
        else:
            diagnosed = "no diagnosis"

        time = score.get("net_time_to_diagnosis_s", score["time_to_diagnosis_s"])
        cells = [
            "yes" if score["root_cause_correct"] else "no",
            "yes" if score["action_correct"] else "no",
            _pct(score["tool_call_precision"]),
            str(score["steps"]),
            _num(time, 2),
        ]
        if not counted:  # waiting for a retry: not a result yet
            cells = ["-"] * len(cells)
        # What the run spent, failed attempts included; priced only for a finished investigation.
        cost = _cost(score["cost_usd"]) if item.get("error") is None else "-"
        lines.append(
            f"| {item['scenario']} |"
            + (f" {item.get('repeat', 0) + 1} |" if repeats else "")
            + f" {item['expected']} | {diagnosed} | {' | '.join(cells)} | "
            f"{_num(score.get('rate_limit_wait_s', 0.0), 2)} | {entry_tokens(item)} | {cost} |"
        )
    lines += [
        "",
        "Time is the time to diagnosis without back-off. 429 wait is the time spent on requests "
        "refused with 429 and on the waits before their retries.",
        *_sessions(meta),
    ]
    return "\n".join(lines) + "\n"


def write_report(run: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out_dir / "results.json", out_dir / "summary.md"
    write_atomic(json_path, json.dumps(run, indent=2, default=str) + "\n")
    write_atomic(md_path, render_markdown(run))
    return json_path, md_path
