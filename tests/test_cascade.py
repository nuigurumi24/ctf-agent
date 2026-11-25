"""Tests for cascade (escalation) mode: tiers run cheapest-first, a failing tier
hands its findings to the next, and the first flag stops the cascade."""

from __future__ import annotations

from backend.agents.swarm import ChallengeSwarm
from backend.config import Settings
from backend.cost_tracker import CostTracker
from backend.prompts import ChallengeMeta
from backend.solver_base import FLAG_FOUND, GAVE_UP, SolverResult


class FakeSolver:
    """Scripted solver: returns a queue of results, records handed-off insights."""

    def __init__(self, model_spec: str, results: list[SolverResult]):
        self.model_spec = model_spec
        self.agent_name = f"chal/{model_spec}"
        self.sandbox = None
        self._results = list(results)
        self.started = False
        self.stopped = False
        self.bumps: list[str] = []

    async def start(self):
        self.started = True

    async def run_until_done_or_gave_up(self) -> SolverResult:
        return self._results.pop(0) if self._results else _gaveup("")

    def bump(self, insights: str):
        self.bumps.append(insights)

    async def stop(self):
        self.stopped = True


def _gaveup(summary: str) -> SolverResult:
    return SolverResult(flag=None, status=GAVE_UP, findings_summary=summary,
                        step_count=5, cost_usd=0.0, log_path="")


def _found(flag: str) -> SolverResult:
    return SolverResult(flag=flag, status=FLAG_FOUND, findings_summary="got it",
                        step_count=7, cost_usd=0.0, log_path="")


def _make_swarm(fakes: dict[str, FakeSolver], **kw) -> ChallengeSwarm:
    settings = Settings(_env_file=None, escalate_mode=True, max_bumps_per_tier=0, **kw)
    swarm = ChallengeSwarm(
        challenge_dir=".", meta=ChallengeMeta(name="chal"), ctfd=None,
        cost_tracker=CostTracker(), settings=settings,
        model_specs=list(fakes.keys()),
    )
    # Return the pre-built fake for each spec instead of a real solver.
    swarm._create_solver = lambda spec: fakes[spec]  # type: ignore[assignment]
    return swarm


async def test_cascade_escalates_and_hands_off_findings():
    t1 = FakeSolver("claude-sdk/sonnet/high", [_gaveup("tier1: base64 layer, key is 'rot13'")])
    t2 = FakeSolver("claude-sdk/opus/high", [_found("flag{ok}")])
    swarm = _make_swarm({t1.model_spec: t1, t2.model_spec: t2})

    result = await swarm.run()

    assert result is not None and result.status == FLAG_FOUND and result.flag == "flag{ok}"
    assert t1.started and t1.stopped  # tier 1 ran and was cleaned up
    assert t2.started and t2.stopped  # tier 2 ran and was cleaned up
    # tier 2 received tier 1's findings as a handoff before its first run
    assert any("tier1" in b for b in t2.bumps), t2.bumps


async def test_cascade_stops_at_first_flag_without_running_later_tiers():
    t1 = FakeSolver("claude-sdk/sonnet/high", [_found("flag{early}")])
    t2 = FakeSolver("claude-sdk/opus/high", [_found("flag{late}")])
    swarm = _make_swarm({t1.model_spec: t1, t2.model_spec: t2})

    result = await swarm.run()

    assert result.flag == "flag{early}"
    assert t1.started
    assert not t2.started  # cheaper tier won; expensive tier never spun up


async def test_first_tier_gets_no_handoff():
    t1 = FakeSolver("claude-sdk/sonnet/high", [_found("flag{x}")])
    swarm = _make_swarm({t1.model_spec: t1})
    await swarm.run()
    assert t1.bumps == []  # nothing to hand off to the very first tier
