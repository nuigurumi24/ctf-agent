"""Budget guard — hard USD caps for the whole run and for each challenge."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.cost_tracker import CostTracker


class BudgetExceededError(Exception):
    """Raised inside a solver run to abort it once a budget is exhausted."""


def budget_violation(cost_tracker: CostTracker, settings: object, challenge_name: str = "") -> str | None:
    """Return a human-readable reason if a budget is exhausted, else None."""
    total_cap = float(getattr(settings, "budget_total_usd", 0) or 0)
    per_cap = float(getattr(settings, "budget_per_challenge_usd", 0) or 0)

    total = cost_tracker.total_cost_usd
    if total_cap > 0 and total >= total_cap:
        return f"total budget exhausted (${total:.2f} / ${total_cap:.2f})"

    if challenge_name and per_cap > 0:
        spent = cost_tracker.cost_for_challenge(challenge_name)
        if spent >= per_cap:
            return f"per-challenge budget exhausted for '{challenge_name}' (${spent:.2f} / ${per_cap:.2f})"
    return None


def total_budget_exhausted(cost_tracker: CostTracker, settings: object) -> bool:
    total_cap = float(getattr(settings, "budget_total_usd", 0) or 0)
    return total_cap > 0 and cost_tracker.total_cost_usd >= total_cap
