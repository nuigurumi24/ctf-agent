"""Rule-based coordinator — no LLM, no extra cost.

Runs the shared event loop: polls CTFd, auto-spawns swarms (easy/low-point first)
up to the concurrency limit, refills freed slots, and kills swarms once solved.
Events are only logged, so the budget goes entirely to solvers.
"""

from __future__ import annotations

import logging
from typing import Any

from backend.agents.coordinator_loop import build_deps, run_event_loop
from backend.config import Settings

logger = logging.getLogger(__name__)


async def run_null_coordinator(
    settings: Settings,
    model_specs: list[str] | None = None,
    challenges_root: str = "challenges",
    no_submit: bool = False,
    msg_port: int = 9400,
) -> dict[str, Any]:
    ctfd, cost_tracker, deps = build_deps(settings, model_specs, challenges_root, no_submit)
    deps.msg_port = msg_port

    async def turn_fn(msg: str) -> None:
        logger.info("[event] %s", msg[:400].replace("\n", " | "))

    return await run_event_loop(deps, ctfd, cost_tracker, turn_fn)
