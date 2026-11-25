"""Tests for the MOD-CTF hardening: submission gate, operator approval, budget."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import pytest
from pydantic_ai.usage import RunUsage

from backend.approval import ApprovalQueue
from backend.budget import budget_violation
from backend.config import Settings
from backend.cost_tracker import CostTracker
from backend.ctfd import SubmitResult
from backend.prompts import ChallengeMeta


@dataclass
class FakeCTFd:
    """Returns queued results in order; raises if the item is an exception."""

    results: list = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    local_mode: bool = False

    async def submit_flag(self, challenge_name: str, flag: str) -> SubmitResult:
        self.calls.append(flag)
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def ok() -> SubmitResult:
    return SubmitResult("correct", "", "CORRECT")


def wrong() -> SubmitResult:
    return SubmitResult("incorrect", "", "INCORRECT")


def make_swarm(ctfd, **settings_kw):
    from backend.agents.swarm import ChallengeSwarm

    settings = Settings(_env_file=None, **settings_kw)
    return ChallengeSwarm(
        challenge_dir=".", meta=ChallengeMeta(name="chal"), ctfd=ctfd,
        cost_tracker=CostTracker(), settings=settings, model_specs=[],
    )


@pytest.fixture(autouse=True)
def fresh_queue(monkeypatch, tmp_path):
    import backend.approval as approval

    q = ApprovalQueue(log_path=str(tmp_path / "candidates.jsonl"))
    monkeypatch.setattr(approval, "_queue", q)
    return q


async def test_transient_error_does_not_burn_flag():
    ctfd = FakeCTFd([RuntimeError("network down"), ok()])
    swarm = make_swarm(ctfd, submit_mode="auto")

    display, confirmed = await swarm.try_submit_flag("flag{x}", "m1")
    assert not confirmed and "SUBMIT ERROR" in display

    display, confirmed = await swarm.try_submit_flag("flag{x}", "m1")
    assert confirmed, display
    assert ctfd.calls == ["flag{x}", "flag{x}"]


async def test_ratelimited_is_retryable_and_not_counted():
    ctfd = FakeCTFd([SubmitResult("ratelimited", "slow down", "RATELIMITED"), ok()])
    swarm = make_swarm(ctfd, submit_mode="auto")
    display, confirmed = await swarm.try_submit_flag("flag{x}", "m1")
    assert not confirmed and "NOT ACCEPTED YET" in display
    assert swarm._wrong_total == 0
    _, confirmed = await swarm.try_submit_flag("flag{x}", "m1")
    assert confirmed


async def test_swarm_wide_wrong_cap():
    ctfd = FakeCTFd([wrong(), wrong()])
    swarm = make_swarm(ctfd, submit_mode="auto", max_wrong_per_challenge=2)
    await swarm.try_submit_flag("flag{a}", "m1")
    await swarm.try_submit_flag("flag{b}", "m2")
    display, confirmed = await swarm.try_submit_flag("flag{c}", "m3")
    assert not confirmed and display.startswith("LOCKED")
    assert ctfd.calls == ["flag{a}", "flag{b}"]


async def test_incorrect_flag_is_deduped():
    ctfd = FakeCTFd([wrong()])
    swarm = make_swarm(ctfd, submit_mode="auto")
    await swarm.try_submit_flag("flag{a}", "m1")
    display, _ = await swarm.try_submit_flag("flag{a}", "m2")
    assert "already tried" in display
    assert len(ctfd.calls) == 1


async def test_manual_mode_waits_for_operator_then_submits(fresh_queue):
    ctfd = FakeCTFd([ok()])
    swarm = make_swarm(ctfd, submit_mode="manual")

    task = asyncio.create_task(swarm.try_submit_flag("flag{m}", "m1"))
    await asyncio.sleep(0.05)
    assert ctfd.calls == []  # nothing reaches CTFd before approval
    [cand] = fresh_queue.list_pending()
    assert cand["flag"] == "flag{m}"

    fresh_queue.decide(cand["id"], "submit")
    display, confirmed = await task
    assert confirmed and ctfd.calls == ["flag{m}"]


async def test_manual_reject_passes_note_and_skips_ctfd(fresh_queue):
    ctfd = FakeCTFd([])
    swarm = make_swarm(ctfd, submit_mode="manual")
    task = asyncio.create_task(swarm.try_submit_flag("flag{bad}", "m1"))
    await asyncio.sleep(0.05)
    fresh_queue.decide(fresh_queue.list_pending()[0]["id"], "reject", "format is FLAG{...}")
    display, confirmed = await task
    assert not confirmed and "format is FLAG{...}" in display
    assert ctfd.calls == [] and swarm._wrong_total == 0


async def test_manual_correct_confirms_without_ctfd(fresh_queue):
    ctfd = FakeCTFd([])
    swarm = make_swarm(ctfd, submit_mode="manual")
    task = asyncio.create_task(swarm.try_submit_flag("flag{hand}", "m1"))
    await asyncio.sleep(0.05)
    fresh_queue.decide(fresh_queue.list_pending()[0]["id"], "correct")
    _, confirmed = await task
    assert confirmed and swarm.confirmed_flag == "flag{hand}" and ctfd.calls == []


async def test_same_candidate_from_two_models_shares_one_entry(fresh_queue):
    swarm = make_swarm(FakeCTFd([ok()]), submit_mode="manual")
    t1 = asyncio.create_task(swarm.try_submit_flag("flag{s}", "m1"))
    t2 = asyncio.create_task(swarm.try_submit_flag("flag{s}", "m2"))
    await asyncio.sleep(0.05)
    pending = fresh_queue.list_pending()
    assert len(pending) == 1
    fresh_queue.decide(pending[0]["id"], "submit")
    results = await asyncio.gather(t1, t2)
    assert all(confirmed for _, confirmed in results)


async def test_approval_timeout(fresh_queue):
    swarm = make_swarm(FakeCTFd([]), submit_mode="manual", approval_timeout_s=0)
    display, confirmed = await swarm.try_submit_flag("flag{t}", "m1")
    assert not confirmed and display.startswith("PENDING")
    assert fresh_queue.list_pending() == []


def test_budget_counts_in_flight_usage():
    settings = Settings(_env_file=None, budget_total_usd=1.0, budget_per_challenge_usd=0.5)
    tracker = CostTracker()
    usage = RunUsage(input_tokens=100_000, output_tokens=40_000)  # Sonnet 5.5: $0.20 + $0.40
    tracker.set_live("chal/claude-sonnet-5-5", usage, "claude-sonnet-5-5", "anthropic")
    assert tracker.cost_for_challenge("chal") == pytest.approx(0.6)
    assert "per-challenge" in (budget_violation(tracker, settings, "chal") or "")
    assert budget_violation(tracker, settings, "other") is None

    tracker.commit_live("chal/claude-sonnet-5-5", "claude-sonnet-5-5", "anthropic")
    assert tracker.live == {} and tracker.total_cost_usd == pytest.approx(0.6)


def test_final_record_replaces_live_estimate():
    tracker = CostTracker()
    usage = RunUsage(input_tokens=1_000_000, output_tokens=0)  # Haiku 5.5: $0.10
    tracker.set_live("chal/claude-haiku-5-5", usage, "claude-haiku-5-5", "anthropic")
    tracker.record("chal/claude-haiku-5-5", usage, "claude-haiku-5-5", "anthropic")
    assert tracker.total_cost_usd == pytest.approx(0.10)


async def test_first_auto_first_submission_is_automatic(fresh_queue):
    ctfd = FakeCTFd([wrong()])
    swarm = make_swarm(ctfd, submit_mode="first_auto")
    display, confirmed = await swarm.try_submit_flag("flag{a}", "m1")
    assert not confirmed and "INCORRECT" in display
    assert ctfd.calls == ["flag{a}"]              # went straight to CTFd, no approval
    assert fresh_queue.list_pending() == []        # operator was not involved
    assert "m1" in swarm._auto_used and swarm._wrong_total == 1


async def test_first_auto_second_submission_from_same_model_needs_approval(fresh_queue):
    # m1 already spent its one auto submission; a fresh candidate must be approved.
    swarm = make_swarm(FakeCTFd([ok()]), submit_mode="first_auto")
    swarm._auto_used.add("m1")

    task = asyncio.create_task(swarm.try_submit_flag("flag{b}", "m1"))
    await asyncio.sleep(0.05)
    assert swarm.ctfd.calls == []                  # not sent to CTFd before approval
    [cand] = fresh_queue.list_pending()
    assert cand["flag"] == "flag{b}"
    fresh_queue.decide(cand["id"], "submit")        # operator lets it through
    display, confirmed = await task
    assert confirmed and swarm.ctfd.calls == ["flag{b}"]


async def test_first_auto_each_model_gets_its_own_auto(fresh_queue):
    ctfd = FakeCTFd([wrong(), wrong()])
    swarm = make_swarm(ctfd, submit_mode="first_auto")
    await swarm.try_submit_flag("flag{a}", "m1")    # m1's auto
    _, confirmed = await swarm.try_submit_flag("flag{b}", "m2")  # m2's own auto
    assert not confirmed and ctfd.calls == ["flag{a}", "flag{b}"]
    assert {"m1", "m2"} <= swarm._auto_used
    assert fresh_queue.list_pending() == []
