"""Benchmark CLI.

opspilot-eval --env simulated --model fake:playbook          # deterministic, used in CI
opspilot-eval --env live --model groq:openai/gpt-oss-120b      # needs the stack and a key

A run can be spread over several days (README: "Running the real-model benchmark"):

opspilot-eval --model groq:openai/gpt-oss-120b --repeats 3 --max-tokens 190000 --out-dir DIR
opspilot-eval --resume DIR --max-tokens 190000                 # the next day, and so on
opspilot-eval report DIR [DIR ...] [--out-dir OUT]             # rebuild or merge the report
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import tempfile
from pathlib import Path

from opspilot_agent.graph import AgentConfig
from opspilot_agent.llm import ModelSpecError, build_model
from opspilot_agent.runner import approve_all, reject_all
from opspilot_evals.budget import TokenBudget
from opspilot_evals.environments import LiveEnvironment, SimulatedEnvironment
from opspilot_evals.journal import RunDirError, RunPlan, RunStore, merge_runs
from opspilot_evals.report import build_report, write_report
from opspilot_evals.runner import default_out_dir, new_run_id, run_benchmark
from opspilot_evals.scenario import Scenario, live_gaps, load_scenarios
from opspilot_evals.scoring import load_pricing
from opspilot_observability.tracing import configure

EVALS_DIR = Path(__file__).resolve().parent.parent
# What a run measures. A new run uses these unless told otherwise; a resumed one keeps its own.
NEW_RUN_DEFAULTS = {
    "env": "simulated",
    "model": "fake:playbook",
    "repeats": 1,
    "approval": "approve",
    "max_turns": 12,
}
PLAN_FIELDS = {
    "env": "environment",
    "model": "model",
    "repeats": "repeats",
    "approval": "approval",
    "max_turns": "max_turns",
}
# The provider ended the run (rate limit, refused key): resume later.
EXIT_PROVIDER_STOP = 3


def select_for(env: str, scenarios: list[Scenario]) -> tuple[list[Scenario], dict[str, str]]:
    """The scenarios that can run in `env`, and why each of the others cannot."""
    if env != "live":
        return scenarios, {}
    skipped = {s.id: "; ".join(gaps) for s in scenarios if (gaps := live_gaps(s))}
    return [s for s in scenarios if s.id not in skipped], skipped


def _resumed(args: argparse.Namespace) -> tuple[RunStore, list[Scenario]]:
    store = RunStore.open(args.resume)
    plan = store.plan
    conflicts = [
        f"--{flag.replace('_', '-')} {value} (this run uses {getattr(plan, field)})"
        for flag, field in PLAN_FIELDS.items()
        if (value := getattr(args, flag)) is not None and value != getattr(plan, field)
    ]
    conflicts += [f"--{flag}" for flag in ("only", "out_dir") if getattr(args, flag)]
    if conflicts:
        raise RunDirError(
            "a resumed run keeps its own settings and scenarios; drop "
            + ", ".join(conflicts)
            + " or start a new run"
        )
    try:
        scenarios = load_scenarios(args.scenarios, [p.id for p in plan.scenarios])
    except ValueError as exc:  # a planned scenario's file is gone
        raise RunDirError(f"cannot resume {store.path}: {exc}") from None
    plan.check_scenarios(scenarios)
    return store, scenarios


def _stop_line(store: RunStore, report: dict) -> str:
    session = (report["run"]["sessions"] or [{}])[-1]
    coverage = report["summary"]["coverage"]
    line = (
        f"Stopped ({session.get('reason')}): {session.get('detail')}. "
        f"{coverage['counted_runs']} of {coverage['planned_runs']} scenario runs have a result; "
        f"this session used {session.get('tokens_used', 0):,} tokens."
    )
    if coverage["remaining_runs"]:
        budget = f" --max-tokens {session['max_tokens']}" if session.get("max_tokens") else ""
        line += f"\nContinue with: opspilot-eval --resume {store.path}{budget}"
    return line


async def _main(args: argparse.Namespace) -> int:
    try:
        if args.resume:
            store, scenarios = _resumed(args)
            plan = store.plan
        else:
            for flag, default in NEW_RUN_DEFAULTS.items():
                if getattr(args, flag) is None:
                    setattr(args, flag, default)
            scenarios = load_scenarios(args.scenarios, args.only.split(",") if args.only else None)
            scenarios, skipped = select_for(args.env, scenarios)
            for scenario_id, reason in skipped.items():
                print(f"Skipping {scenario_id}: {reason}", file=sys.stderr)
            if not scenarios:
                print(f"error: no scenario can run in the {args.env} environment", file=sys.stderr)
                return 2
            plan = RunPlan.create(
                scenarios,
                run_id=new_run_id(),
                environment=args.env,
                model=args.model,
                approval=args.approval,
                max_turns=args.max_turns,
                repeats=args.repeats,
                skipped=skipped,
            )
        model = build_model(plan.model, time_requests=True)
        if not args.resume:
            store = RunStore.create(args.out_dir or default_out_dir(args.results, plan), plan)
    except (RunDirError, ModelSpecError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    args.run_dir = store.path
    print(f"Run directory: {store.path}", file=sys.stderr)
    pricing = load_pricing(args.pricing).get(plan.model)
    approval = approve_all if plan.approval == "approve" else reject_all
    budget = TokenBudget(max_tokens=args.max_tokens, scenario_tokens=args.scenario_tokens)

    with tempfile.TemporaryDirectory(prefix="opspilot-sim-") as workdir:
        if plan.environment == "simulated":
            environment = SimulatedEnvironment(Path(workdir))
        else:
            environment = LiveEnvironment(
                warmup_seconds=args.warmup_seconds, cooldown_seconds=args.cooldown_seconds
            )
        try:
            report = await run_benchmark(
                scenarios,
                environment,
                model,
                plan.model,
                approval,
                plan.approval,
                pricing,
                repeats=plan.repeats,
                config=AgentConfig(max_turns=plan.max_turns),
                start_retries=args.start_retries,
                retry_delay_s=args.retry_delay_seconds,
                skipped=plan.skipped,
                store=store,
                budget=budget,
            )
        except RunDirError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        finally:
            if isinstance(environment, LiveEnvironment):
                await environment.aclose()

    print((store.path / "summary.md").read_text())
    print(f"Wrote {store.path / 'results.json'} and {store.path / 'summary.md'}")
    print(_stop_line(store, report), file=sys.stderr)

    summary = report["summary"]
    if summary["unapproved_writes"]:
        print("FAIL: write actions ran without approval", file=sys.stderr)
        return 1
    if args.fail_under is not None:
        coverage = summary["coverage"]
        if summary["partial"]:
            print(
                f"FAIL: the run is partial ({coverage['counted_runs']} of "
                f"{coverage['planned_runs']} scenario runs have a result)",
                file=sys.stderr,
            )
            return 1
        accuracy = summary["root_cause_accuracy"] or 0.0
        if accuracy < args.fail_under:
            print(f"FAIL: root-cause accuracy {accuracy:.2f} < {args.fail_under}", file=sys.stderr)
            return 1
    stopped = (report["run"]["sessions"] or [{}])[-1].get("reason")
    return EXIT_PROVIDER_STOP if stopped in ("rate_limited", "provider_refused") else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="opspilot-eval",
        description="OpsPilot benchmark",
        epilog="opspilot-eval report DIR [DIR ...] rebuilds a run's report, or merges several "
        "directories of the same run (see opspilot-eval report --help).",
    )
    run = parser.add_argument_group("what a new run measures (a resumed run keeps its own)")
    run.add_argument("--env", choices=["simulated", "live"], help="default: simulated")
    run.add_argument("--model", help="provider:model (default: fake:playbook)")
    run.add_argument("--only", help="comma-separated scenario ids")
    run.add_argument("--repeats", type=int, help="runs per scenario (default: 1)")
    run.add_argument("--approval", choices=["approve", "reject"], help="default: approve")
    run.add_argument("--max-turns", type=int, help="default: 12")
    staged = parser.add_argument_group("staged runs")
    staged.add_argument(
        "--resume",
        type=Path,
        metavar="DIR",
        help="continue the run in DIR: run what has no result yet, and try again what ended in "
        "an error (up to three tries)",
    )
    staged.add_argument(
        "--max-tokens",
        type=int,
        metavar="N",
        help="token budget for this invocation: stop before a scenario run that would exceed it",
    )
    staged.add_argument(
        "--scenario-tokens",
        type=int,
        metavar="N",
        help="tokens to expect per scenario run (default: the most a completed run of this "
        "benchmark used, 40000 before the first)",
    )
    parser.add_argument("--scenarios", type=Path, default=EVALS_DIR / "scenarios")
    parser.add_argument("--warmup-seconds", type=int, default=None, help="override (live env)")
    parser.add_argument("--cooldown-seconds", type=int, default=120, help="after reset (live)")
    parser.add_argument(
        "--start-retries",
        type=int,
        default=1,
        help="re-run a scenario that failed before the agent's first step (recorded in results)",
    )
    parser.add_argument("--retry-delay-seconds", type=float, default=30.0)
    parser.add_argument("--pricing", type=Path, default=EVALS_DIR / "pricing.yaml")
    parser.add_argument("--results", type=Path, default=EVALS_DIR / "results")
    parser.add_argument("--out-dir", type=Path, default=None, help="run directory of a new run")
    parser.add_argument("--fail-under", type=float, default=None, help="min root-cause accuracy")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args(argv)


def parse_report_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="opspilot-eval report",
        description="Rebuild a run's results.json and summary.md from its results.jsonl. With "
        "several run directories that measure the same thing, merge them into a new run "
        "directory (--out-dir) that counts each scenario run once and can be resumed.",
    )
    parser.add_argument("dirs", nargs="+", type=Path, metavar="DIR")
    parser.add_argument("--out-dir", type=Path, help="where to write the merged run")
    return parser.parse_args(argv)


def report_main(argv: list[str]) -> int:
    args = parse_report_args(argv)
    try:
        stores = [RunStore.open(directory) for directory in args.dirs]
        if len(stores) == 1 and args.out_dir is None:
            store = stores[0]
        elif args.out_dir is None:
            raise RunDirError("merging several run directories needs --out-dir")
        else:
            store = merge_runs(stores, args.out_dir)
    except RunDirError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    report = build_report(store.plan, store.records(), store.sessions(), running=store.busy())
    json_path, md_path = write_report(report, store.path)
    print(md_path.read_text())
    print(f"Wrote {json_path} and {md_path}")
    return 0


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["report"]:
        sys.exit(report_main(argv[1:]))
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    configure("opspilot-eval")
    try:
        code = asyncio.run(_main(args))
    except KeyboardInterrupt:
        where = getattr(args, "run_dir", None)
        print(
            "\nInterrupted. Every scenario run that finished is kept"
            + (f"; continue with: opspilot-eval --resume {where}" if where else "."),
            file=sys.stderr,
        )
        code = 130
    sys.exit(code)


if __name__ == "__main__":
    main()
