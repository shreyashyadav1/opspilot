"""Keep one invocation of a run inside a token budget, such as a provider's daily allowance.

Before each scenario run the budget checks that the tokens used so far plus an estimate for the
next run stay within `max_tokens`, and the run stops cleanly before one that would not. The
estimate is `scenario_tokens` when set, otherwise the most any completed investigation of this
run has used (in any session), otherwise DEFAULT_SCENARIO_TOKENS.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# On 2026-10-29 a sizing probe of payments-latency-spike with groq:openai/gpt-oss-120b on
# simulated telemetry used 33.7K tokens (12 turns, 11 tool calls); this leaves some headroom.
DEFAULT_SCENARIO_TOKENS = 40_000


@dataclass
class TokenBudget:
    max_tokens: int | None = None
    scenario_tokens: int | None = None
    initial_estimate: int = DEFAULT_SCENARIO_TOKENS
    used: int = 0
    largest_seen: int = 0

    def observe(self, tokens: int) -> None:
        """Usage of a completed investigation: what the next one may need."""
        self.largest_seen = max(self.largest_seen, tokens)

    def spend(self, tokens: int) -> None:
        """Tokens a model call of this invocation used, counted as soon as it returns."""
        self.used += tokens

    def estimate(self) -> tuple[int, str]:
        if self.scenario_tokens is not None:
            return self.scenario_tokens, "set with --scenario-tokens"
        if self.largest_seen:
            return self.largest_seen, "the most a completed run of this benchmark used"
        return self.initial_estimate, "the default before any run completed"

    @property
    def left(self) -> int | None:
        return None if self.max_tokens is None else self.max_tokens - self.used

    def fits_next(self) -> bool:
        return self.max_tokens is None or self.used + self.estimate()[0] <= self.max_tokens

    def describe(self) -> dict[str, Any]:
        estimate, basis = self.estimate()
        return {
            "tokens_used": self.used,
            "max_tokens": self.max_tokens,
            "tokens_left": self.left,
            "next_estimate": estimate,
            "estimate_basis": basis,
        }
