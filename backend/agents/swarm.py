"""ChallengeSwarm — Parallel solvers racing on one challenge."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from backend.agents.solver import Solver
from backend.cost_tracker import CostTracker
from backend.ctfd import CTFdClient
from backend.message_bus import ChallengeMessageBus
from backend.models import DEFAULT_MODELS, provider_from_spec
from backend.prompts import ChallengeMeta
from backend.solver_base import (
    BUDGET_EXHAUSTED,
    CANCELLED,
    ERROR,
    FLAG_FOUND,
    GAVE_UP,
    QUOTA_ERROR,
    SolverProtocol,
    SolverResult,
)

if TYPE_CHECKING:
    from backend.config import Settings

logger = logging.getLogger(__name__)


# Quota fallback: map subscription-backed providers to API-backed equivalents
QUOTA_FALLBACK: dict[str, str] = {
    "claude-sdk/claude-opus-4-6": "bedrock/us.anthropic.claude-opus-4-6-v1",
    "codex/gpt-5.4": "azure/gpt-5.4",
    "codex/gpt-5.4-mini": "azure/gpt-5.4-mini",
    "codex/gpt-5.3-codex-spark": "zen/gpt-5.3-codex-spark",
}


def _quota_fallback_spec(model_spec: str) -> str | None:
    return QUOTA_FALLBACK.get(model_spec)


@dataclass
class ChallengeSwarm:
    """Parallel solvers racing on one challenge."""

    challenge_dir: str
    meta: ChallengeMeta
    ctfd: CTFdClient
    cost_tracker: CostTracker
    settings: Settings
    model_specs: list[str] = field(default_factory=lambda: list(DEFAULT_MODELS))
    no_submit: bool = False
    coordinator_inbox: asyncio.Queue | None = None

    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    solvers: dict[str, SolverProtocol] = field(default_factory=dict)
    findings: dict[str, str] = field(default_factory=dict)
    winner: SolverResult | None = None
    confirmed_flag: str | None = None
    _flag_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _submit_count: dict[str, int] = field(default_factory=dict)  # per-model wrong submission count
    _submitted_flags: set[str] = field(default_factory=set)  # dedup exact flags
    _last_submit_time: dict[str, float] = field(default_factory=dict)  # per-model last submit timestamp
    _wrong_total: int = 0  # wrong CTFd submissions across all models
    _auto_used: set[str] = field(default_factory=set)  # models that already used their 1 auto submit
    message_bus: ChallengeMessageBus = field(default_factory=ChallengeMessageBus)

    def _create_solver(self, model_spec: str):
        """Create the right solver type based on provider.

        - claude-sdk/* → ClaudeSolver (Claude Agent SDK, subscription-first)
        - codex/* → CodexSolver (Codex App Server, subscription-first)
        - agy/* → AgySolver (Antigravity CLI in-container, subscription-first)
        - bedrock/*, azure/*, zen/*, google/* → Pydantic AI Solver (API)
        """
        provider = provider_from_spec(model_spec)

        def _submit_fn(flag): return self.try_submit_flag(flag, model_spec)
        _notify = self._make_notify_fn(model_spec)

        if provider == "agy":
            from backend.agents.agy_solver import AgySolver
            return AgySolver(
                model_spec=model_spec,
                challenge_dir=self.challenge_dir,
                meta=self.meta,
                ctfd=self.ctfd,
                cost_tracker=self.cost_tracker,
                settings=self.settings,
                cancel_event=self.cancel_event,
                no_submit=self.no_submit,
                submit_fn=_submit_fn,
                message_bus=self.message_bus,
                notify_coordinator=_notify,
            )

        if provider == "claude-sdk":
            from backend.agents.claude_solver import ClaudeSolver
            return ClaudeSolver(
                model_spec=model_spec,
                challenge_dir=self.challenge_dir,
                meta=self.meta,
                ctfd=self.ctfd,
                cost_tracker=self.cost_tracker,
                settings=self.settings,
                cancel_event=self.cancel_event,
                no_submit=self.no_submit,
                submit_fn=_submit_fn,
                message_bus=self.message_bus,
                notify_coordinator=_notify,
            )

        if provider == "codex":
            from backend.agents.codex_solver import CodexSolver
            return CodexSolver(
                model_spec=model_spec,
                challenge_dir=self.challenge_dir,
                meta=self.meta,
                ctfd=self.ctfd,
                cost_tracker=self.cost_tracker,
                settings=self.settings,
                cancel_event=self.cancel_event,
                no_submit=self.no_submit,
                submit_fn=_submit_fn,
                message_bus=self.message_bus,
                notify_coordinator=_notify,
            )

        return self._create_pydantic_solver(model_spec)

    def _make_notify_fn(self, model_spec: str):
        """Create a callback that pushes solver messages to the coordinator inbox."""
        async def _notify(message: str) -> None:
            if self.coordinator_inbox:
                self.coordinator_inbox.put_nowait(
                    f"[{self.meta.name}/{model_spec}] {message}"
                )
        return _notify

    def _create_pydantic_solver(self, model_spec: str, sandbox=None, owns_sandbox: bool | None = None) -> Solver:
        """Create a Pydantic AI solver. Pass sandbox to reuse an existing container (quota fallback)."""
        solver = Solver(
            model_spec=model_spec,
            challenge_dir=self.challenge_dir,
            meta=self.meta,
            ctfd=self.ctfd,
            cost_tracker=self.cost_tracker,
            settings=self.settings,
            cancel_event=self.cancel_event,
            sandbox=sandbox,
            owns_sandbox=owns_sandbox,
        )
        solver.deps.message_bus = self.message_bus
        solver.deps.model_spec = model_spec
        solver.deps.no_submit = self.no_submit
        solver.deps.submit_fn = lambda flag: self.try_submit_flag(flag, model_spec)
        solver.deps.notify_coordinator = self._make_notify_fn(model_spec)
        return solver

    def _gather_sibling_insights(self, exclude_model: str) -> str:
        parts: list[str] = []
        for model, finding in self.findings.items():
            if model != exclude_model and finding:
                parts.append(f"[{model}]: {finding}")
        return "\n\n".join(parts) if parts else "No sibling insights available yet."

    # Escalating cooldowns after incorrect submissions (per model)
    SUBMISSION_COOLDOWNS = [0, 30, 120, 300, 600]  # 0s, 30s, 2min, 5min, 10min

    def _setting(self, name: str, default):
        return getattr(self.settings, name, default)

    async def try_submit_flag(self, flag: str, model_spec: str) -> tuple[str, bool]:
        """Gated flag submission. Returns (display, is_confirmed).

        Order: dedup -> swarm-wide wrong-answer cap -> per-model cooldown ->
        operator approval (manual mode) -> CTFd. A flag is only remembered as
        tried once CTFd (or the operator) has actually rejected it, so transient
        failures (rate limits, network errors, paused CTF) can be retried.
        """
        normalized = flag.strip()
        if not normalized:
            return "Empty flag — nothing to submit.", False

        async with self._flag_lock:
            gate = self._submission_gate(normalized, model_spec)
            if gate is not None:
                return gate

        # Decide whether this submission needs operator approval.
        #   manual      -> always approve
        #   auto        -> never approve
        #   first_auto  -> the model's FIRST real submission is automatic; the 2nd+
        #                  needs approval (a human can check it should instead escalate
        #                  to the next model rather than burn more wrong attempts).
        mode = self._setting("submit_mode", "manual")
        needs_approval = (model_spec in self._auto_used) if mode == "first_auto" else (mode != "auto")

        if needs_approval:
            from backend.approval import TIMEOUT, get_queue
            decision, note = await get_queue().request(
                self.meta.name, normalized, model_spec,
                timeout_s=float(self._setting("approval_timeout_s", 1800)),
            )
            if decision == "correct":
                async with self._flag_lock:
                    self.confirmed_flag = normalized
                return f'CORRECT — "{normalized}" confirmed by the operator.', True
            if decision == "reject":
                async with self._flag_lock:
                    self._submitted_flags.add(normalized)
                    self._record_wrong(model_spec, counts_against_ctfd=False)
                extra = f" Operator note: {note}" if note else ""
                return f'INCORRECT — "{normalized}" rejected by the operator.{extra}', False
            if decision == TIMEOUT:
                return (
                    "PENDING — the operator has not reviewed this candidate yet. "
                    "Keep verifying it (and look for stronger evidence); you may resubmit later.",
                    False,
                )
            # decision == "submit": fall through to CTFd

        async with self._flag_lock:
            if self.confirmed_flag:
                return f"ALREADY SOLVED — flag already confirmed: {self.confirmed_flag}", True
            try:
                result = await self.ctfd.submit_flag(self.meta.name, normalized)
            except Exception as e:
                logger.warning(f"[{self.meta.name}] submit error: {e}")
                return f"SUBMIT ERROR — {e}. Not counted as wrong; retry later.", False

            if result.status in ("correct", "already_solved"):
                self._auto_used.add(model_spec)
                self.confirmed_flag = normalized
                return result.display, True
            if result.status == "incorrect":
                self._auto_used.add(model_spec)  # first real submission used; next needs approval
                self._submitted_flags.add(normalized)
                self._record_wrong(model_spec, counts_against_ctfd=True)
                return result.display, False
            # ratelimited / paused / unknown: transient, do not burn the flag
            return (
                f"NOT ACCEPTED YET — CTFd returned '{result.status}' ({result.message}). "
                "Not counted as wrong; wait and retry later.",
                False,
            )

    def _submission_gate(self, normalized: str, model_spec: str) -> tuple[str, bool] | None:
        if self.confirmed_flag:
            return f"ALREADY SOLVED — flag already confirmed: {self.confirmed_flag}", True
        if normalized in self._submitted_flags:
            return "INCORRECT — already tried this exact flag.", False

        max_wrong = int(self._setting("max_wrong_per_challenge", 5))
        if max_wrong > 0 and self._wrong_total >= max_wrong:
            return (
                f"LOCKED — {self._wrong_total} wrong submissions on this challenge already. "
                "No more submissions are allowed; report your best candidate in the final answer.",
                False,
            )

        wrong_count = self._submit_count.get(model_spec, 0)
        cooldown = self.SUBMISSION_COOLDOWNS[min(wrong_count, len(self.SUBMISSION_COOLDOWNS) - 1)]
        if cooldown > 0:
            elapsed = time.monotonic() - self._last_submit_time.get(model_spec, 0)
            if elapsed < cooldown:
                return (
                    f"COOLDOWN — wait {int(cooldown - elapsed)}s before submitting again. "
                    f"You have {wrong_count} incorrect submissions. "
                    "Use this time to do deeper analysis and verify your flag.",
                    False,
                )
        return None

    def _record_wrong(self, model_spec: str, counts_against_ctfd: bool) -> None:
        self._submit_count[model_spec] = self._submit_count.get(model_spec, 0) + 1
        self._last_submit_time[model_spec] = time.monotonic()
        if counts_against_ctfd:
            self._wrong_total += 1

    async def _run_solver(
        self, model_spec: str, max_bumps: int | None = None, initial_insights: str | None = None
    ) -> SolverResult | None:
        solver = self._create_solver(model_spec)
        self.solvers[model_spec] = solver

        try:
            result, final_solver = await self._run_solver_loop(
                solver, model_spec, max_bumps=max_bumps, initial_insights=initial_insights
            )
            solver = final_solver
            return result
        except Exception as e:
            logger.error(f"[{self.meta.name}/{model_spec}] Fatal: {e}", exc_info=True)
            return None
        finally:
            await solver.stop()

    async def _run_solver_loop(
        self, solver, model_spec: str,
        max_bumps: int | None = None, initial_insights: str | None = None,
    ) -> tuple[SolverResult, SolverProtocol]:
        """Inner loop: start → run → bump → run → ...

        max_bumps: stop and return after this many bumps without a flag (cascade
        escalation). None = bump indefinitely until a sibling wins or cancel (parallel).
        initial_insights: handed-off findings from an earlier cascade tier, injected
        before the first run so the model builds on them instead of starting cold.
        """
        bump_count = 0
        consecutive_errors = 0
        result = SolverResult(
            flag=None, status=CANCELLED, findings_summary="",
            step_count=0, cost_usd=0.0, log_path="",
        )
        await solver.start()
        if initial_insights:
            solver.bump(initial_insights)

        while not self.cancel_event.is_set():
            result = await solver.run_until_done_or_gave_up()

            # Only broadcast useful findings — skip errors and broken solvers
            if (result.status not in (ERROR, QUOTA_ERROR)
                    and not (result.step_count == 0 and result.cost_usd == 0)
                    and result.findings_summary
                    and not result.findings_summary.startswith(("Error:", "Turn failed:"))):
                self.findings[model_spec] = result.findings_summary
                await self.message_bus.post(model_spec, result.findings_summary[:500])

            if result.status == FLAG_FOUND:
                self.cancel_event.set()
                self.winner = result
                logger.info(
                    f"[{self.meta.name}] Flag found by {model_spec}: {result.flag}"
                )
                self._emit_writeup(result, model_spec, solver)
                return result, solver

            if result.status in (CANCELLED, BUDGET_EXHAUSTED):
                break

            # Quota exhaustion: fall back to API-backed Pydantic AI solver
            if result.status == QUOTA_ERROR:
                fallback_spec = (
                    _quota_fallback_spec(model_spec)
                    if getattr(self.settings, "allow_api_fallback", False)
                    else None
                )
                if fallback_spec:
                    logger.warning(
                        f"[{self.meta.name}/{model_spec}] Quota exhausted — falling back to {fallback_spec}"
                    )
                    existing_sandbox = solver.sandbox
                    # Detach sandbox from old solver so stop() doesn't destroy it
                    solver.sandbox = None  # type: ignore[assignment]
                    await solver.stop()
                    solver = self._create_pydantic_solver(fallback_spec, sandbox=existing_sandbox, owns_sandbox=True)
                    self.solvers[model_spec] = solver
                    await solver.start()
                    continue
                # No fallback available, treat as error
                break

            if result.status in (GAVE_UP, ERROR):
                if result.step_count == 0 and result.cost_usd == 0:
                    logger.warning(
                        f"[{self.meta.name}/{model_spec}] Broken (0 steps, $0) — not bumping"
                    )
                    break

                # Track consecutive errors — stop after 3 in a row
                if result.status == ERROR:
                    consecutive_errors += 1
                    if consecutive_errors >= 3:
                        logger.warning(
                            f"[{self.meta.name}/{model_spec}] {consecutive_errors} consecutive errors — giving up"
                        )
                        break
                else:
                    consecutive_errors = 0

                from backend.budget import budget_violation
                reason = budget_violation(self.cost_tracker, self.settings, self.meta.name)
                if reason:
                    logger.warning(f"[{self.meta.name}/{model_spec}] Not bumping: {reason}")
                    break

                if max_bumps is not None and bump_count >= max_bumps:
                    logger.info(
                        f"[{self.meta.name}/{model_spec}] Tier used {bump_count} bumps "
                        f"(status={result.status}) — escalating to next tier"
                    )
                    break

                bump_count += 1
                # Cooldown between bumps — check cancellation during wait
                try:
                    await asyncio.wait_for(
                        self.cancel_event.wait(),
                        timeout=min(bump_count * 30, 300),
                    )
                    break  # cancelled during cooldown
                except TimeoutError:
                    pass  # cooldown elapsed, proceed with bump
                insights = self._gather_sibling_insights(model_spec)
                solver.bump(insights)
                logger.info(
                    f"[{self.meta.name}/{model_spec}] Bumped ({bump_count}), resuming"
                )
                continue

        return result, solver

    async def run(self) -> SolverResult | None:
        """Solve the challenge. Escalation (cascade) by default, else parallel race."""
        if getattr(self.settings, "escalate_mode", True) and self.model_specs:
            return await self._run_cascade()
        return await self._run_parallel()

    async def _run_cascade(self) -> SolverResult | None:
        """Sequential escalation: run each model tier in order (cheapest first).

        A tier that finds the flag wins immediately and stops the cascade. Otherwise
        its findings are handed to the next (stronger) tier, which builds on them
        instead of starting over. Stops at the first flag, cancellation, or budget.
        """
        from backend.budget import budget_violation

        max_bumps = int(getattr(self.settings, "max_bumps_per_tier", 2))
        for i, spec in enumerate(self.model_specs):
            if self.cancel_event.is_set():
                break
            reason = budget_violation(self.cost_tracker, self.settings, self.meta.name)
            if reason:
                logger.warning(f"[{self.meta.name}] Stopping cascade: {reason}")
                break

            initial = self._gather_sibling_insights(spec) if i > 0 else None
            if initial == "No sibling insights available yet.":
                initial = None
            logger.info(
                f"[{self.meta.name}] Cascade tier {i + 1}/{len(self.model_specs)}: {spec}"
                + (" (with handoff)" if initial else "")
            )
            result = await self._run_solver(spec, max_bumps=max_bumps, initial_insights=initial)

            if result and result.status == FLAG_FOUND:
                self.winner = result
                self.cancel_event.set()
                return result
            if result and result.status in (CANCELLED, BUDGET_EXHAUSTED):
                break

        self.cancel_event.set()
        return self.winner

    async def _run_parallel(self) -> SolverResult | None:
        """Run all solvers in parallel. Returns the winner's result or None."""
        tasks = [
            asyncio.create_task(self._run_solver(spec), name=f"solver-{spec}")
            for spec in self.model_specs
        ]

        try:
            while tasks:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

                for task in done:
                    try:
                        result = task.result()
                    except Exception:
                        continue
                    if result and result.status == FLAG_FOUND:
                        self.kill()
                        for p in pending:
                            p.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                        return result

                tasks = list(pending)

            self.cancel_event.set()
            return self.winner
        except Exception as e:
            logger.error(f"[{self.meta.name}] Swarm error: {e}", exc_info=True)
            self.cancel_event.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            return None

    def _emit_writeup(self, result, model_spec: str, solver) -> None:
        """Write a Markdown writeup once a flag is confirmed. Never fatal."""
        if not getattr(self.settings, "generate_writeups", True):
            return
        if not self.confirmed_flag:  # only when the submission actually succeeded
            return
        try:
            from backend.writeup import build_writeup, save_writeup
            trace_path = getattr(getattr(solver, "tracer", None), "path", None)
            content = build_writeup(self.meta, self.confirmed_flag, model_spec, result, trace_path)
            path = save_writeup(
                self.meta.name, content, getattr(self.settings, "writeups_dir", "writeups")
            )
            logger.info("[%s] WriteUp saved: %s", self.meta.name, path)
        except Exception as e:
            logger.warning("[%s] WriteUp generation failed: %s", self.meta.name, e)

    def kill(self) -> None:
        """Cancel all agents for this challenge."""
        self.cancel_event.set()
        from backend.approval import get_queue
        get_queue().drop_challenge(self.meta.name)

    def get_status(self) -> dict:
        """Get per-agent progress and findings."""
        return {
            "challenge": self.meta.name,
            "cancelled": self.cancel_event.is_set(),
            "winner": self.winner.flag if self.winner else None,
            "agents": {
                spec: {
                    "findings": self.findings.get(spec, ""),
                    "status": "running" if spec in self.solvers and not self.cancel_event.is_set()
                             else ("won" if self.winner and self.winner.flag else "finished"),
                }
                for spec in self.model_specs
            },
        }
