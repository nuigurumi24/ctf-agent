"""Operator approval queue for flag candidates (manual submit mode).

A solver that finds a candidate flag blocks on `ApprovalQueue.request()` until a
human decides via `ctf-approve` (HTTP on the operator endpoint):

- "submit":  the agent submits the flag to CTFd and reports the real verdict
- "correct": the operator already submitted it by hand and it was accepted
- "reject":  the flag is wrong or must not be submitted (an optional note is passed back)
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

DECISIONS = ("submit", "correct", "reject")
TIMEOUT = "timeout"


@dataclass
class Candidate:
    id: int
    challenge: str
    flag: str
    model: str
    created: float
    future: asyncio.Future = field(repr=False)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "challenge": self.challenge,
            "flag": self.flag,
            "model": self.model,
            "waiting_s": int(time.time() - self.created),
        }


class ApprovalQueue:
    def __init__(self, log_path: str = "logs/candidates.jsonl") -> None:
        self._ids = itertools.count(1)
        self._pending: dict[int, Candidate] = {}
        self._log_path = Path(log_path)

    def _log(self, event: str, **data) -> None:
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": time.time(), "event": event, **data}, ensure_ascii=False) + "\n")
        except OSError:
            pass

    async def request(self, challenge: str, flag: str, model: str, timeout_s: float) -> tuple[str, str]:
        """Wait for an operator decision. Returns (decision, note); decision may be "timeout"."""
        # Same flag for the same challenge already waiting: share the decision
        existing = next(
            (c for c in self._pending.values() if c.challenge == challenge and c.flag == flag), None
        )
        if existing is None:
            cand = Candidate(
                id=next(self._ids), challenge=challenge, flag=flag, model=model,
                created=time.time(), future=asyncio.get_running_loop().create_future(),
            )
            self._pending[cand.id] = cand
            self._log("candidate", **cand.to_dict())
            # Bell + banner so the operator notices
            print(
                f"\a\n=== FLAG CANDIDATE #{cand.id} [{challenge}] from {model} ===\n"
                f"    {flag}\n"
                f"    approve: uv run ctf-approve {cand.id} submit | correct | reject [note]\n",
                file=sys.stderr, flush=True,
            )
        else:
            cand = existing

        try:
            return await asyncio.wait_for(asyncio.shield(cand.future), timeout=timeout_s)
        except TimeoutError:
            if self._pending.pop(cand.id, None) is not None:
                self._log("timeout", id=cand.id, challenge=challenge, flag=flag)
            return TIMEOUT, ""

    def decide(self, cand_id: int, decision: str, note: str = "") -> str:
        if decision not in DECISIONS:
            return f"unknown decision '{decision}' (use one of {', '.join(DECISIONS)})"
        cand = self._pending.pop(cand_id, None)
        if cand is None:
            return f"no pending candidate #{cand_id}"
        if not cand.future.done():
            cand.future.set_result((decision, note))
        self._log("decision", id=cand_id, challenge=cand.challenge, flag=cand.flag, decision=decision, note=note)
        return f"#{cand_id} [{cand.challenge}] {cand.flag} -> {decision}"

    def drop_challenge(self, challenge: str) -> None:
        """Discard pending candidates once a challenge is solved."""
        for cid in [c.id for c in self._pending.values() if c.challenge == challenge]:
            cand = self._pending.pop(cid)
            if not cand.future.done():
                cand.future.set_result(("reject", "challenge already solved"))

    def list_pending(self) -> list[dict]:
        return [c.to_dict() for c in sorted(self._pending.values(), key=lambda c: c.id)]


_queue: ApprovalQueue | None = None


def get_queue() -> ApprovalQueue:
    global _queue
    if _queue is None:
        _queue = ApprovalQueue()
    return _queue
