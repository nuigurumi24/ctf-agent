"""Unit tests for AgySolver (flag extraction + submit/bump flow), no Docker."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import backend.agents.agy_solver as mod
from backend.agy_stream import AgyRun
from backend.prompts import ChallengeMeta
from backend.solver_base import ERROR, FLAG_FOUND, GAVE_UP, QUOTA_ERROR


@pytest.mark.parametrize("text,expected", [
    ("FLAG: flag{abc}", "flag{abc}"),
    ("working...\nFLAG: CTF{x y z}\ndone", "CTF{x y z}"),
    ("the answer is flag{deadbeef} probably", "flag{deadbeef}"),
    ("FLAG: `flag{quoted}`", "flag{quoted}"),
    ("no flag anywhere here", None),
    ("FLAG: flag{flag}", None),   # placeholder is rejected
    ("", None),
])
def test_extract_flag(text, expected):
    assert mod._extract_flag(text) == expected


class _StubTracer:
    path = "logs/stub.jsonl"

    def __init__(self, *a, **k):
        pass

    def event(self, *a, **k):
        pass

    def tool_call(self, *a, **k):
        pass

    def tool_result(self, *a, **k):
        pass

    def usage(self, *a, **k):
        pass

    def close(self):
        pass


def _make_solver(monkeypatch, run, submit_fn=None, no_submit=False):
    monkeypatch.setattr(mod, "SolverTracer", _StubTracer)

    async def _fake_turn(sandbox, prompt, *, model, conversation_id=None, timeout_s=600):
        _fake_turn.last_prompt = prompt
        _fake_turn.last_cid = conversation_id
        return run

    monkeypatch.setattr(mod, "run_agy_turn", _fake_turn)

    settings = SimpleNamespace(
        sandbox_image="ctf-sandbox", container_memory_limit="1g",
        agy_mount_ca_certs=False, agy_turn_timeout_s=5,
    )
    solver = mod.AgySolver(
        model_spec="agy/gemini-3.8-flash-medium",
        challenge_dir=".", meta=ChallengeMeta(name="t", category="misc"),
        ctfd=None, cost_tracker=None, settings=settings,
        no_submit=no_submit, submit_fn=submit_fn,
    )
    solver._system_prompt = "SYS"  # skip start()/Docker
    return solver, _fake_turn


def _run(response, status="SUCCESS", **kw):
    return AgyRun(conversation_id="c1", status=status, response=response,
                  saw_result=True, **kw)


async def test_flag_confirmed_returns_flag_found(monkeypatch):
    calls = []

    async def submit_fn(flag):
        calls.append(flag)
        return "CORRECT", True

    solver, _ = _make_solver(monkeypatch, _run("FLAG: flag{win}"), submit_fn=submit_fn)
    res = await solver.run_until_done_or_gave_up()
    assert res.status == FLAG_FOUND and res.flag == "flag{win}"
    assert solver._confirmed is True and calls == ["flag{win}"]


async def test_rejected_flag_gives_up_and_feeds_back(monkeypatch):
    async def submit_fn(flag):
        return "INCORRECT — wrong flag", False

    solver, fake = _make_solver(monkeypatch, _run("FLAG: flag{nope}"), submit_fn=submit_fn)
    res = await solver.run_until_done_or_gave_up()
    assert res.status == GAVE_UP and solver._confirmed is False
    # The rejection is carried into the next turn's prompt (resumed by conversation id).
    assert solver._conversation_id == "c1"
    next_prompt = solver._build_prompt()
    assert "was not accepted" in next_prompt and "flag{nope}" in next_prompt


async def test_no_flag_gives_up_with_findings(monkeypatch):
    solver, _ = _make_solver(monkeypatch, _run("still investigating the binary"))
    res = await solver.run_until_done_or_gave_up()
    assert res.status == GAVE_UP
    assert "still investigating" in res.findings_summary


async def test_no_tool_turn_with_tokens_is_not_flagged_broken(monkeypatch):
    # agy's cost is always 0, so the swarm's broken check is just step_count==0.
    # A turn that invoked the model (tokens>0) but made no tool calls must still
    # report >=1 step so the cascade bumps/retries instead of writing it off.
    run = AgyRun(conversation_id="c1", status="SUCCESS", response="Let me look into this.",
                 saw_result=True, usage={"total_tokens": 500})
    solver, _ = _make_solver(monkeypatch, run)
    res = await solver.run_until_done_or_gave_up()
    assert res.status == GAVE_UP and res.step_count >= 1


async def test_no_submit_treats_flag_as_found(monkeypatch):
    solver, _ = _make_solver(monkeypatch, _run("FLAG: flag{dry}"), no_submit=True)
    res = await solver.run_until_done_or_gave_up()
    assert res.status == FLAG_FOUND and res.flag == "flag{dry}"
    assert solver._confirmed is False  # dry run never confirms


async def test_quota_error_classified(monkeypatch):
    run = AgyRun(conversation_id="c1", status="ERROR", error="quota exhausted", saw_result=True)
    solver, _ = _make_solver(monkeypatch, run)
    res = await solver.run_until_done_or_gave_up()
    assert res.status == QUOTA_ERROR


async def test_plain_error_classified(monkeypatch):
    run = AgyRun(conversation_id="c1", status="ERROR", error="segfault boom", saw_result=True)
    solver, _ = _make_solver(monkeypatch, run)
    res = await solver.run_until_done_or_gave_up()
    assert res.status == ERROR


async def test_first_turn_uses_system_prompt_no_conversation(monkeypatch):
    solver, fake = _make_solver(monkeypatch, _run("nothing"))
    await solver.run_until_done_or_gave_up()
    assert fake.last_cid is None            # first turn has no conversation id
    assert "SYS" in fake.last_prompt         # first turn carries the full system prompt
