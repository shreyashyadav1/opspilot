"""Fakes for staged-run tests: the playbook model, reporting token usage like a hosted model."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr

from opspilot_agent.graph import AgentConfig
from opspilot_agent.llm.fake import PlaybookChatModel
from opspilot_agent.runner import approve_all
from opspilot_evals.budget import TokenBudget
from opspilot_evals.environments import SimulatedEnvironment
from opspilot_evals.journal import RunPlan, RunStore
from opspilot_evals.runner import new_run_id, run_benchmark
from opspilot_evals.scenario import load_scenarios
from opspilot_evals.scoring import Pricing

SCENARIOS = Path(__file__).resolve().parents[2] / "evals" / "scenarios"
# Three scenarios in the order the run takes them (scenario files are read in name order).
IDS = ["payments-latency-spike", "orders-db-pool-exhaustion", "storefront-bad-config-deploy"]
# The playbook takes four model calls per scenario.
CALLS_PER_SCENARIO = 4
TOKENS_PER_CALL = 1_100
TOKENS_PER_SCENARIO = CALLS_PER_SCENARIO * TOKENS_PER_CALL


class MeteredPlaybook(PlaybookChatModel):
    """The playbook, reporting 1,000 input and 100 output tokens for every call. Calls listed in
    `fail_calls` (counted from 1 across the whole run) raise `failure` instead, and the call
    `hang_on` never returns, as a slow provider would not, until the run is cancelled."""

    fail_calls: frozenset[int] = frozenset()
    failure: Any = None
    hang_on: int | None = None
    _calls: int = PrivateAttr(default=0)
    _hung: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)

    @property
    def calls(self) -> int:
        return self._calls

    async def wait_until_hung(self) -> None:
        await asyncio.wait_for(self._hung.wait(), timeout=60)

    async def _agenerate(self, messages: list[Any], *args: Any, **kwargs: Any) -> ChatResult:
        self._calls += 1
        if self._calls == self.hang_on:
            self._hung.set()
            await asyncio.Event().wait()
        if self._calls in self.fail_calls:
            raise self.failure or RuntimeError("upstream connect error")
        result = super()._generate(messages, *args, **kwargs)
        message = result.generations[0].message
        usage = {"input_tokens": 1_000, "output_tokens": 100, "total_tokens": TOKENS_PER_CALL}
        return ChatResult(
            generations=[
                ChatGeneration(message=message.model_copy(update={"usage_metadata": usage}))
            ]
        )


class ProviderError(Exception):
    """Carries what an OpenAI SDK status error carries: a status code and an error code."""

    def __init__(self, status_code: int, code: str | None = None) -> None:
        super().__init__(f"Error code: {status_code} - {code or 'error'}")
        self.status_code = status_code
        self.code = code


def new_store(directory: Path, ids: list[str] = IDS, repeats: int = 1) -> RunStore:
    plan = RunPlan.create(
        load_scenarios(SCENARIOS, ids),
        run_id=new_run_id(),
        environment="simulated",
        model="fake:playbook",
        approval="approve",
        max_turns=AgentConfig().max_turns,
        repeats=repeats,
    )
    return RunStore.create(directory, plan)


async def run(
    store: RunStore, model: PlaybookChatModel, budget: TokenBudget | None = None
) -> dict[str, Any]:
    """One invocation of the run in `store`, as `opspilot-eval` (or `--resume`) would make it."""
    return await run_benchmark(
        load_scenarios(SCENARIOS, [s.id for s in store.plan.scenarios]),
        SimulatedEnvironment(store.path.parent / f"{store.path.name}-simulation"),
        model,
        store.plan.model,
        approve_all,
        "approve",
        Pricing(input=0.15, output=0.60),
        retry_delay_s=0,
        store=store,
        budget=budget,
    )
