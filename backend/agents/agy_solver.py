"""Antigravity CLI (`agy`) solver — runs agy headless *inside* the Docker sandbox.

Unlike the Claude SDK solver (in-process hooks) or Pydantic solver (named tools),
`agy` is a standalone CLI with no Python SDK. We run it inside the sandbox
container (see backend/agy_driver), parse its stream-json, extract the flag from
its final output (`FLAG: <value>`), and submit via the swarm's gate (submit_fn).
A rejected flag is fed back on the next turn, which resumes agy by conversation id.
"""

from __future__ import annotations

import asyncio
import logging
import re

from backend.agy_driver import agy_sandbox_mounts, run_agy_turn, seed_agy_home
from backend.models import model_id_from_spec
from backend.prompts import ChallengeMeta, build_prompt, list_distfiles
from backend.sandbox import DockerSandbox
from backend.solver_base import CANCELLED, ERROR, FLAG_FOUND, GAVE_UP, QUOTA_ERROR, SolverResult
from backend.tracing import SolverTracer

logger = logging.getLogger(__name__)

_FLAG_LINE = re.compile(r"^\s*FLAG:\s*(.+?)\s*$", re.MULTILINE | re.IGNORECASE)
_FLAG_FMT = re.compile(r"[A-Za-z0-9_]{2,}\{[^}\n]{1,200}\}")
_PLACEHOLDERS = {"flag{flag}", "flag{placeholder}", "ctf{flag}", "flag{...}", "flag{xxx}"}

_SUBMIT_INSTRUCTION = (
    "\n## Submitting\n"
    "Do NOT run any submit command or tool. When you are confident you have the "
    "REAL flag, print it on its own line exactly as:\n"
    "FLAG: <the flag>\n"
    "then stop. Submission is handled for you."
)


def _extract_flag(text: str) -> str | None:
    if not text:
        return None
    m = _FLAG_LINE.search(text)
    if m:
        cand = m.group(1).strip().strip("`").strip().strip('"').strip("'")
        if cand and cand.lower() not in _PLACEHOLDERS:
            return cand
    m2 = _FLAG_FMT.search(text)
    if m2 and m2.group(0).lower() not in _PLACEHOLDERS:
        return m2.group(0)
    return None


class AgySolver:
    """Solver backend driving the Antigravity CLI inside a Docker sandbox."""

    def __init__(
        self,
        model_spec: str,
        challenge_dir: str,
        meta: ChallengeMeta,
        ctfd,
        cost_tracker,
        settings,
        cancel_event: asyncio.Event | None = None,
        no_submit: bool = False,
        submit_fn=None,
        message_bus=None,
        notify_coordinator=None,
    ) -> None:
        self.model_spec = model_spec
        self.model_id = model_id_from_spec(model_spec)  # e.g. "gemini-3.8-flash-medium"
        self.challenge_dir = challenge_dir
        self.meta = meta
        self.ctfd = ctfd
        self.cost_tracker = cost_tracker
        self.settings = settings
        self.cancel_event = cancel_event or asyncio.Event()
        self.no_submit = no_submit
        self.submit_fn = submit_fn
        self.message_bus = message_bus
        self.notify_coordinator = notify_coordinator

        binds, env = agy_sandbox_mounts(
            include_ca_certs=bool(getattr(settings, "agy_mount_ca_certs", False)),
        )
        self.sandbox = DockerSandbox(
            image=getattr(settings, "sandbox_image", "ctf-sandbox"),
            challenge_dir=challenge_dir,
            memory_limit=getattr(settings, "container_memory_limit", "4g"),
            extra_binds=binds,
            env=env,
        )
        self.tracer = SolverTracer(meta.name, self.model_id)
        self.agent_name = f"{meta.name}/{self.model_id}"

        self._system_prompt = ""
        self._conversation_id: str | None = None
        self._bump_insights: str | None = None
        self._submit_feedback: str | None = None
        self._flag: str | None = None
        self._confirmed = False
        self._findings = ""
        self._step_count = 0

    async def start(self) -> None:
        await self.sandbox.start()
        await seed_agy_home(self.sandbox)
        arch = (await self.sandbox.exec("uname -m", timeout_s=10)).stdout.strip() or "unknown"
        self._system_prompt = build_prompt(
            self.meta, list_distfiles(self.challenge_dir), container_arch=arch,
            has_named_tools=False, has_webhook=False,
        ) + _SUBMIT_INSTRUCTION
        self.tracer.event("start", challenge=self.meta.name, model=self.model_id)
        logger.info(f"[{self.agent_name}] agy solver started")

    def _build_prompt(self) -> str:
        if self._conversation_id is None:
            return (
                self._system_prompt
                + "\n\nSolve this challenge now. Use your tools to read the provided "
                "files and investigate. When you have the flag, print `FLAG: <flag>` "
                "on its own line and stop."
            )
        parts: list[str] = ["Your previous attempt did not yield a confirmed flag."]
        if self._submit_feedback:
            parts.append(self._submit_feedback)
        if self._bump_insights:
            parts.append(f"Insights from other attempts:\n{self._bump_insights}")
        parts.append(
            "Try a different approach; do not repeat what failed. "
            "When confident, print `FLAG: <flag>` on its own line and stop."
        )
        return "\n\n".join(parts)

    async def run_until_done_or_gave_up(self) -> SolverResult:
        if not self._system_prompt:
            await self.start()
        if self.cancel_event.is_set():
            return self._result(CANCELLED)

        steps_before = self._step_count
        prompt = self._build_prompt()
        self._submit_feedback = None
        self._bump_insights = None
        timeout_s = int(getattr(self.settings, "agy_turn_timeout_s", 600))

        try:
            run = await run_agy_turn(
                self.sandbox, prompt, model=self.model_id,
                conversation_id=self._conversation_id, timeout_s=timeout_s,
            )
        except asyncio.CancelledError:
            return self._result(CANCELLED)
        except Exception as e:
            logger.error(f"[{self.agent_name}] agy turn error: {e}", exc_info=True)
            self._findings = f"Error: {e}"
            self.tracer.event("error", error=str(e))
            return self._result(ERROR)

        if run.conversation_id:
            self._conversation_id = run.conversation_id
        for tc in run.tool_calls:
            self._step_count += 1
            self.tracer.tool_call(tc.name, tc.parameters, self._step_count)
            if tc.output:
                self.tracer.tool_result(tc.name, tc.output, self._step_count)
        if run.total_tokens:
            self.tracer.usage(run.input_tokens, run.output_tokens, 0, 0.0)

        run_steps = self._step_count - steps_before
        # agy is subscription-backed (cost_usd always 0), so the swarm's broken-solver
        # check collapses to step_count==0. A turn that actually invoked the model (burned
        # tokens) did real work even if it made no tool calls — count it so a flaky
        # no-tool turn gets bumped/retried instead of being written off as broken.
        if run_steps == 0 and run.total_tokens:
            run_steps = 1

        if run.status == "ERROR" or not run.saw_result:
            err = run.error or "no result event"
            self._findings = f"Error: {err}"
            self.tracer.event("error", error=err)
            low = err.lower()
            if any(k in low for k in ("quota", "rate", "limit", "exhaust", "authentication")):
                return self._result(QUOTA_ERROR, run_steps=run_steps)
            return self._result(ERROR, run_steps=run_steps)

        self._findings = (run.final_text or "")[:2000]
        flag = _extract_flag(run.final_text)

        if flag:
            if self.no_submit:
                self._flag = flag
                self.tracer.event("flag_found_dry", flag=flag)
                return self._result(FLAG_FOUND, run_steps=run_steps)
            if self.submit_fn:
                display, confirmed = await self.submit_fn(flag)
            else:
                from backend.tools.core import do_submit_flag
                display, confirmed = await do_submit_flag(self.ctfd, self.meta.name, flag)
            if confirmed:
                self._flag = flag
                self._confirmed = True
                self.tracer.event("flag_confirmed", flag=flag)
                return self._result(FLAG_FOUND, run_steps=run_steps)
            # Not accepted — feed the result back so the next turn tries again.
            self._submit_feedback = f"The flag `{flag}` was not accepted: {display}"
            self.tracer.event("flag_rejected", flag=flag, detail=display[:200])

        return self._result(GAVE_UP, run_steps=run_steps)

    def bump(self, insights: str) -> None:
        self._bump_insights = insights
        self.tracer.event("bump", insights=insights[:500])
        logger.info(f"[{self.agent_name}] Bumped (conversation {self._conversation_id})")

    def _result(self, status: str, run_steps: int | None = None) -> SolverResult:
        self.tracer.event("finish", status=status, flag=self._flag, confirmed=self._confirmed)
        return SolverResult(
            flag=self._flag, status=status,
            findings_summary=self._findings[:2000],
            step_count=run_steps if run_steps is not None else self._step_count,
            cost_usd=0.0,  # subscription-backed: no per-token dollar cost
            log_path=self.tracer.path,
        )

    async def stop(self) -> None:
        try:
            if self.sandbox:
                await self.sandbox.stop()
        finally:
            self.tracer.close()
