"""The run directory, so one benchmark run can be spread over several days and stopped any time.

    run.json         what the run measures, written once: environment, model, approval policy,
                     turn limit, repeats, and the scenarios with a fingerprint of each
    results.jsonl    one line per finished scenario run, appended and flushed to disk the moment
                     it finishes, so a crash or Ctrl-C loses at most the scenario in flight
    sessions.jsonl   one line when an invocation starts and one when it stops: why it stopped,
                     the tokens it used against its budget, and what was left
    results.json     the report, rebuilt from the files above after every scenario run
    summary.md

Every scenario x repeat counts once (`resolve`). Its first final record counts: an investigation
that ran to its end, whatever its diagnosis (right, wrong, or none within the turn limit), or one
that ended because the provider refused the model's own output, which is the model's failure.
Any other error is tried again when the run is resumed, up to MAX_TRIES tries in all; after that
its last error counts as a failed investigation. A rate limit or refused credentials stop the run
instead and do not use up a try. Records of a scenario run after the one that counts (from a
merge, or two runs of the same directory) are ignored and reported as duplicates.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from opspilot_evals.scenario import FAULT_CATEGORY, Scenario

try:
    import fcntl
except ImportError:  # Windows: runs are not locked there
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

FORMAT = 1
MAX_TRIES = 3
# Errors that stop the run and say nothing about the scenario, so they never use up a try.
STOPPING_ERRORS = frozenset({"rate_limit", "provider"})

Key = tuple[str, int]


class RunDirError(Exception):
    """The run directory cannot be used as asked."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def fingerprint(scenario: Scenario) -> str:
    """Changes whenever the scenario's definition does, so a resumed run cannot mix versions."""
    text = json.dumps(scenario.model_dump(mode="json"), sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class PlannedScenario(BaseModel):
    id: str
    fault_type: str
    category: str
    fingerprint: str


class RunPlan(BaseModel):
    format: int = FORMAT
    run_id: str
    created_at: str
    environment: str
    model: str
    approval: str
    max_turns: int
    repeats: int = Field(ge=1)
    scenarios: list[PlannedScenario] = Field(min_length=1)
    skipped: dict[str, str] = Field(default_factory=dict)
    merged_from: list[str] = Field(default_factory=list)

    @classmethod
    def create(
        cls,
        scenarios: list[Scenario],
        *,
        run_id: str,
        environment: str,
        model: str,
        approval: str,
        max_turns: int,
        repeats: int,
        skipped: dict[str, str] | None = None,
    ) -> RunPlan:
        return cls(
            run_id=run_id,
            created_at=now(),
            environment=environment,
            model=model,
            approval=approval,
            max_turns=max_turns,
            repeats=repeats,
            scenarios=[
                PlannedScenario(
                    id=s.id,
                    fault_type=s.fault.type,
                    category=FAULT_CATEGORY[s.fault.type].value,
                    fingerprint=fingerprint(s),
                )
                for s in scenarios
            ],
            skipped=skipped or {},
        )

    def keys(self) -> list[Key]:
        """Every scenario x repeat in the order they run: each scenario once before any scenario
        a second time, so a run that stops early still covers as many scenarios as it can."""
        return [(s.id, repeat) for repeat in range(self.repeats) for s in self.scenarios]

    def differences(self, other: RunPlan) -> list[str]:
        """What `other` measures differently; empty when the two plans can share results."""
        found = [
            f"{name} {getattr(self, name)!r} vs {getattr(other, name)!r}"
            for name in ("environment", "model", "approval", "max_turns", "repeats", "skipped")
            if getattr(self, name) != getattr(other, name)
        ]
        mine = {s.id: s.fingerprint for s in self.scenarios}
        theirs = {s.id: s.fingerprint for s in other.scenarios}
        if mine != theirs:
            changed = sorted(i for i in mine.keys() | theirs.keys() if mine.get(i) != theirs.get(i))
            found.append(f"scenarios differ: {', '.join(changed)}")
        return found

    def check_scenarios(self, scenarios: list[Scenario]) -> None:
        """Refuse scenario definitions that changed since the run started."""
        current = {s.id: fingerprint(s) for s in scenarios}
        changed = [p.id for p in self.scenarios if current.get(p.id) != p.fingerprint]
        if changed:
            raise RunDirError(
                f"scenario definitions changed since this run started: {', '.join(changed)}. "
                "Results from two versions of a scenario would be mixed; start a new run."
            )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    items = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            items.append(json.loads(line))
        except json.JSONDecodeError:
            # A line cut short by a crash mid-write: it was never a finished record.
            log.warning("%s line %d is not complete JSON; ignoring it", path, number)
    return items


def _append_line(path: Path, item: dict[str, Any]) -> None:
    data = json.dumps(item, default=str, separators=(",", ":")) + "\n"
    with path.open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell():
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) != b"\n":
                data = "\n" + data  # start after a line a crash cut short
        handle.write(data.encode())
        handle.flush()
        os.fsync(handle.fileno())


def write_atomic(path: Path, text: str) -> None:
    """Readers (the agent API, say) see the old file or the new one, never half of one. The
    temporary name is the writer's own, so a report rebuilt while the run writes one is safe."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
    temporary.write_text(text)
    os.replace(temporary, path)


class RunStore:
    def __init__(self, path: Path, plan: RunPlan) -> None:
        self.path = path
        self.plan = plan

    @classmethod
    def create(cls, path: Path, plan: RunPlan) -> RunStore:
        if (path / "run.json").exists() or (path / "results.jsonl").exists():
            raise RunDirError(f"{path} already holds a run; continue it with --resume {path}")
        path.mkdir(parents=True, exist_ok=True)
        write_atomic(path / "run.json", plan.model_dump_json(indent=2) + "\n")
        return cls(path, plan)

    @classmethod
    def open(cls, path: Path) -> RunStore:
        try:
            raw = json.loads((path / "run.json").read_text())
        except FileNotFoundError:
            raise RunDirError(f"{path} holds no run (there is no {path / 'run.json'})") from None
        except (OSError, ValueError) as exc:
            raise RunDirError(f"cannot read {path / 'run.json'}: {exc}") from None
        if raw.get("format") != FORMAT:
            raise RunDirError(f"{path / 'run.json'} has format {raw.get('format')!r}, not {FORMAT}")
        try:
            return cls(path, RunPlan.model_validate(raw))
        except ValidationError as exc:
            raise RunDirError(f"{path / 'run.json'} is not a valid run plan: {exc}") from None

    def records(self) -> list[dict[str, Any]]:
        return _read_jsonl(self.path / "results.jsonl")

    def sessions(self) -> list[dict[str, Any]]:
        return _read_jsonl(self.path / "sessions.jsonl")

    def append_record(self, record: dict[str, Any]) -> None:
        _append_line(self.path / "results.jsonl", record)

    def log_session(self, event: dict[str, Any]) -> None:
        _append_line(self.path / "sessions.jsonl", event)

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold the run for one invocation. A second invocation on the same directory would run
        the same scenarios twice and spend the budget twice, so it is refused."""
        with (self.path / "run.json").open("rb") as handle:
            if fcntl is not None:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    raise RunDirError(f"another opspilot-eval is running in {self.path}") from None
            yield

    def busy(self) -> bool:
        """Whether an invocation holds the run right now."""
        if fcntl is None:
            return False
        with (self.path / "run.json").open("rb") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                return True
            return False


def merge_runs(stores: list[RunStore], out: Path) -> RunStore:
    """One run directory holding every record of `stores`, which must measure the same thing.
    `resolve` then counts each scenario run once, so overlapping directories add nothing twice."""
    first = stores[0]
    for other in stores[1:]:
        if found := first.plan.differences(other.plan):
            raise RunDirError(
                f"{other.path} does not measure what {first.path} does: {'; '.join(found)}"
            )
    # Directory names only: a published run should not carry the paths of someone's machine.
    plan = first.plan.model_copy(update={"merged_from": [s.path.name for s in stores]})
    merged = RunStore.create(out, plan)
    for record in sorted((r for s in stores for r in s.records()), key=_finished):
        merged.append_record(record)
    events = {json.dumps(e, sort_keys=True): e for s in stores for e in s.sessions()}
    for event in sorted(events.values(), key=lambda e: e.get("at", "")):
        merged.log_session(event)
    return merged


def key_of(record: dict[str, Any]) -> Key:
    return record["scenario"], int(record.get("repeat", 0))


def key_name(key: Key) -> str:
    return f"{key[0]}#{key[1]}"


def is_final(record: dict[str, Any]) -> bool:
    return record.get("error") is None or record.get("error_kind") == "model"


def _finished(record: dict[str, Any]) -> str:
    return str(record.get("finished_at", ""))


@dataclass
class Resolution:
    # The latest state of every scenario run tried so far, in report order (scenario, repeat).
    # `counted` says whether it is in the metrics.
    entries: list[dict[str, Any]]
    # What is left to run, in run order: never tried, or ended in an error with tries left.
    pending: list[Key]
    duplicates: int = 0
    outside_plan: int = 0

    @property
    def counted(self) -> list[dict[str, Any]]:
        return [e for e in self.entries if e["counted"]]


def _entry(record: dict[str, Any], earlier: list[dict[str, Any]], counted: bool) -> dict[str, Any]:
    return {
        **record,
        "counted": counted,
        "tries": len(earlier) + 1,
        "earlier_errors": [
            {"error": r.get("error"), "error_kind": r.get("error_kind"), "at": r.get("finished_at")}
            for r in earlier
        ],
    }


def resolve(plan: RunPlan, records: list[dict[str, Any]]) -> Resolution:
    keys = plan.keys()
    wanted = set(keys)
    by_key: dict[Key, list[dict[str, Any]]] = {}
    outside = 0
    # By finish time, so records merged from several directories interleave as they happened;
    # the sort is stable, so the records of one file keep their order.
    for record in sorted(records, key=_finished):
        key = key_of(record)
        if key in wanted:
            by_key.setdefault(key, []).append(record)
        else:
            outside += 1
    entries: dict[Key, dict[str, Any]] = {}
    pending: list[Key] = []
    duplicates = 0
    for key in keys:
        tried = by_key.get(key, [])
        final = next((i for i, record in enumerate(tried) if is_final(record)), None)
        if final is not None:
            duplicates += len(tried) - final - 1
            entries[key] = _entry(tried[final], tried[:final], counted=True)
        elif tried:
            used = sum(record.get("error_kind") not in STOPPING_ERRORS for record in tried)
            given_up = used >= MAX_TRIES
            entries[key] = _entry(tried[-1], tried[:-1], counted=given_up)
            if not given_up:
                pending.append(key)
        else:
            pending.append(key)
    order = {s.id: index for index, s in enumerate(plan.scenarios)}
    ordered = [entries[key] for key in sorted(entries, key=lambda k: (order[k[0]], k[1]))]
    return Resolution(ordered, pending, duplicates, outside)


def session_summaries(events: list[dict[str, Any]], running: bool = False) -> list[dict[str, Any]]:
    """One entry per invocation, from its start and stop events. `running`: an invocation holds
    the run now, so the latest one without a stop event is still going; any other without one
    was killed or crashed before it could write it."""
    sessions: dict[str, dict[str, Any]] = {}
    for event in events:
        session = sessions.setdefault(event["session"], {"session": event["session"]})
        details = {k: v for k, v in event.items() if k not in ("event", "session", "at")}
        if event.get("event") == "start":
            session.update(details, started_at=event.get("at"))
        elif event.get("event") == "stop":
            session.update(details, stopped_at=event.get("at"))
    ordered = sorted(sessions.values(), key=lambda s: s.get("started_at") or "")
    for session in ordered:
        session.setdefault("reason", None)
    if running and ordered and ordered[-1]["reason"] is None:
        ordered[-1]["reason"] = "running"
    return ordered
