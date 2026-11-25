"""Shared coordinator event loop — used by both Claude SDK and Codex coordinators."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from backend.config import Settings
from backend.cost_tracker import CostTracker
from backend.ctfd import CTFdClient
from backend.deps import CoordinatorDeps
from backend.models import DEFAULT_MODELS
from backend.poller import CTFdPoller
from backend.prompts import ChallengeMeta

logger = logging.getLogger(__name__)

# Callable type for a coordinator turn: (message) -> None
TurnFn = Callable[[str], Coroutine[Any, Any, None]]


def build_deps(
    settings: Settings,
    model_specs: list[str] | None = None,
    challenges_root: str = "challenges",
    no_submit: bool = False,
    challenge_dirs: dict[str, str] | None = None,
    challenge_metas: dict[str, ChallengeMeta] | None = None,
) -> tuple[CTFdClient, CostTracker, CoordinatorDeps]:
    """Create CTFd client, cost tracker, and coordinator deps."""
    ctfd = CTFdClient(
        base_url=settings.ctfd_url,
        token=settings.ctfd_token,
        username=settings.ctfd_user,
        password=settings.ctfd_pass,
        local_mode=settings.local_mode,
        challenges_root=challenges_root,
    )
    cost_tracker = CostTracker()
    specs = model_specs or list(DEFAULT_MODELS)
    Path(challenges_root).mkdir(parents=True, exist_ok=True)

    deps = CoordinatorDeps(
        ctfd=ctfd,
        cost_tracker=cost_tracker,
        settings=settings,
        model_specs=specs,
        challenges_root=challenges_root,
        no_submit=no_submit,
        max_concurrent_challenges=getattr(settings, "max_concurrent_challenges", 10),
        challenge_dirs=challenge_dirs or {},
        challenge_metas=challenge_metas or {},
    )

    # Pre-load already-pulled challenges
    for d in Path(challenges_root).iterdir():
        meta_path = d / "metadata.yml"
        if meta_path.exists():
            meta = ChallengeMeta.from_yaml(meta_path)
            if meta.name not in deps.challenge_dirs:
                deps.challenge_dirs[meta.name] = str(d)
                deps.challenge_metas[meta.name] = meta

    return ctfd, cost_tracker, deps


async def run_event_loop(
    deps: CoordinatorDeps,
    ctfd: CTFdClient,
    cost_tracker: CostTracker,
    turn_fn: TurnFn,
    status_interval: int = 60,
) -> dict[str, Any]:
    """Run the shared coordinator event loop.

    Args:
        deps: Coordinator dependencies (shared state).
        ctfd: CTFd client (for poller).
        cost_tracker: Cost tracker.
        turn_fn: Async function that sends a message to the coordinator LLM.
        status_interval: Seconds between status updates.
    """
    poller = CTFdPoller(ctfd=ctfd, interval_s=float(getattr(deps.settings, "ctfd_poll_interval_s", 15.0)))
    await poller.start()

    # Start operator endpoint (messages + flag approvals)
    msg_server = await start_operator_server(deps.operator_inbox, deps.msg_port)

    logger.info(
        "Coordinator starting: %d models, %d challenges, %d solved",
        len(deps.model_specs),
        len(poller.known_challenges),
        len(poller.known_solved),
    )

    # Team-mode safety banner: skipping teammate-solved challenges relies on a
    # team_id. Warn loudly if the account is individual, so a wrong assumption
    # surfaces at startup instead of silently working already-solved challenges.
    scope = await ctfd.auth_scope()
    if scope["mode"] in ("user", "unknown"):
        logger.warning("⚠️  Solve detection: %s", scope["detail"])
    else:
        logger.info("Solve detection: %s", scope["detail"])

    unsolved = poller.known_challenges - poller.known_solved
    initial_msg = (
        f"CTF is LIVE. {len(poller.known_challenges)} challenges, "
        f"{len(poller.known_solved)} solved.\n"
        f"Unsolved: {sorted(unsolved) if unsolved else 'NONE'}\n"
        "Fetch challenges and spawn swarms for all unsolved."
    )

    try:
        await turn_fn(initial_msg)

        # Auto-spawn swarms for unsolved challenges if coordinator LLM didn't
        await _auto_spawn_unsolved(deps, poller)

        last_status = asyncio.get_event_loop().time()
        budget_announced = False

        while True:
            from backend.budget import total_budget_exhausted
            if total_budget_exhausted(cost_tracker, deps.settings):
                if not budget_announced:
                    budget_announced = True
                    logger.warning(
                        "TOTAL BUDGET EXHAUSTED ($%.2f) - stopping all swarms. "
                        "Raise BUDGET_TOTAL_USD and restart to continue.",
                        cost_tracker.total_cost_usd,
                    )
                    for swarm in deps.swarms.values():
                        swarm.kill()
            else:
                # Fill freed capacity with the next unsolved, not-yet-attempted challenge
                await _auto_spawn_unsolved(deps, poller)

            events = []
            evt = await poller.get_event(timeout=5.0)
            if evt:
                events.append(evt)
            events.extend(poller.drain_events())

            # Auto-kill swarms for solved challenges
            for evt in events:
                if evt.kind == "challenge_solved" and evt.challenge_name in deps.swarms:
                    swarm = deps.swarms[evt.challenge_name]
                    if not swarm.cancel_event.is_set():
                        swarm.kill()
                        logger.info("Auto-killed swarm for: %s", evt.challenge_name)

            parts: list[str] = []
            for evt in events:
                if evt.kind == "new_challenge":
                    parts.append(f"NEW CHALLENGE: '{evt.challenge_name}' appeared. Spawn a swarm.")
                    # Auto-spawn for new challenges
                    await _auto_spawn_one(deps, evt.challenge_name)
                elif evt.kind == "challenge_solved":
                    parts.append(f"SOLVED: '{evt.challenge_name}' — swarm auto-killed.")

            # Detect finished swarms
            for name, task in list(deps.swarm_tasks.items()):
                if task.done():
                    deps.attempted.add(name)
                    parts.append(f"SOLVER FINISHED: Swarm for '{name}' completed. Check results or retry.")
                    deps.swarm_tasks.pop(name, None)

            # Drain solver-to-coordinator messages
            while True:
                try:
                    solver_msg = deps.coordinator_inbox.get_nowait()
                    parts.append(f"SOLVER MESSAGE: {solver_msg}")
                except asyncio.QueueEmpty:
                    break

            # Drain operator messages
            while True:
                try:
                    op_msg = deps.operator_inbox.get_nowait()
                    parts.append(f"OPERATOR MESSAGE: {op_msg}")
                    logger.info("Operator message: %s", op_msg[:200])
                except asyncio.QueueEmpty:
                    break

            # Periodic status update — only when there are active swarms or other events
            now = asyncio.get_event_loop().time()
            if now - last_status >= status_interval:
                last_status = now
                active = [n for n, t in deps.swarm_tasks.items() if not t.done()]
                solved_set = poller.known_solved
                unsolved_set = poller.known_challenges - solved_set
                status_line = (
                    f"STATUS: {len(solved_set)} solved, {len(unsolved_set)} unsolved, "
                    f"{len(active)} active swarms. Cost: ${cost_tracker.total_cost_usd:.2f}"
                )
                # Only send to coordinator if there's something happening
                if active or parts:
                    parts.append(status_line)
                else:
                    logger.info(f"Event -> coordinator: {status_line}")

            if parts:
                msg = "\n\n".join(parts)
                logger.info("Event -> coordinator: %s", msg[:200])
                await turn_fn(msg)

    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Coordinator shutting down...")
    except Exception as e:
        logger.error("Coordinator fatal: %s", e, exc_info=True)
    finally:
        if msg_server:
            msg_server.close()
            await msg_server.wait_closed()
        await poller.stop()
        for swarm in deps.swarms.values():
            swarm.kill()
        for task in deps.swarm_tasks.values():
            task.cancel()
        if deps.swarm_tasks:
            await asyncio.gather(*deps.swarm_tasks.values(), return_exceptions=True)
        cost_tracker.log_summary()
        try:
            await ctfd.close()
        except Exception:
            pass

    return {
        "results": deps.results,
        "total_cost_usd": cost_tracker.total_cost_usd,
        "total_tokens": cost_tracker.total_tokens,
    }


async def _auto_spawn_one(deps: CoordinatorDeps, challenge_name: str) -> None:
    """Auto-spawn a swarm for a single challenge if not already running."""
    if challenge_name in deps.swarms or challenge_name in deps.attempted or challenge_name in deps.skipped:
        return
    active = sum(1 for t in deps.swarm_tasks.values() if not t.done())
    if active >= deps.max_concurrent_challenges:
        return
    try:
        from backend.agents.coordinator_core import do_spawn_swarm
        result = await do_spawn_swarm(deps, challenge_name)
        logger.info(f"Auto-spawn {challenge_name}: {result[:100]}")
    except Exception as e:
        logger.warning(f"Auto-spawn failed for {challenge_name}: {e}")


async def _auto_spawn_unsolved(deps: CoordinatorDeps, poller) -> None:
    """Auto-spawn swarms for all unsolved challenges that don't have active swarms."""
    unsolved = poller.known_challenges - poller.known_solved

    def priority(name: str) -> tuple:
        stub = poller.stubs.get(name, {})
        # Cheap/easy first: low points, then most solves
        return (stub.get("value") or 0, -(stub.get("solves") or 0), name)

    for name in sorted(unsolved, key=priority):
        active = sum(1 for t in deps.swarm_tasks.values() if not t.done())
        if active >= deps.max_concurrent_challenges:
            break
        await _auto_spawn_one(deps, name)


def _http_response(writer: asyncio.StreamWriter, code: int, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode()
    reason = {200: "OK", 400: "Bad Request", 404: "Not Found"}.get(code, "OK")
    writer.write(
        f"HTTP/1.1 {code} {reason}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n\r\n".encode() + body
    )


OPERATOR_PORT_FILE = Path("logs/operator_port")


async def start_operator_server(inbox: asyncio.Queue | None, port: int = 9400) -> asyncio.Server | None:
    """Tiny localhost HTTP endpoint for the operator.

    POST /msg     {"message": "..."}                              -> coordinator inbox
    GET  /pending                                                 -> pending flag candidates
    POST /decide  {"id": 1, "decision": "submit", "note": "..."}  -> resolve a candidate
    """
    from backend.approval import get_queue

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5)
            headers: dict[str, str] = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5)
                if line in (b"\r\n", b"\n", b""):
                    break
                if b":" in line:
                    k, v = line.decode().split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            parts = request_line.decode().split()
            method = parts[0] if parts else ""
            path = parts[1] if len(parts) > 1 else "/"
            content_length = int(headers.get("content-length", 0))
            data: dict = {}
            if content_length > 0:
                body = await asyncio.wait_for(reader.readexactly(content_length), timeout=5)
                try:
                    data = json.loads(body)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    data = {"message": body.decode("utf-8", errors="replace")}

            if method == "GET" and path == "/pending":
                _http_response(writer, 200, {"pending": get_queue().list_pending()})
            elif method == "POST" and path == "/decide":
                try:
                    result = get_queue().decide(
                        int(data.get("id")), str(data.get("decision", "")), str(data.get("note", ""))
                    )
                    _http_response(writer, 200, {"ok": True, "result": result})
                except (TypeError, ValueError):
                    _http_response(writer, 400, {"error": "id (int) and decision required"})
            elif method == "POST" and path in ("/", "/msg") and data.get("message"):
                if inbox is None:
                    _http_response(writer, 400, {"error": "no coordinator running (single-challenge mode)"})
                else:
                    message = str(data["message"])
                    inbox.put_nowait(message)
                    _http_response(writer, 200, {"ok": True, "queued": message[:200]})
            else:
                _http_response(
                    writer, 404,
                    {"error": "unknown route", "routes": ["POST /msg", "GET /pending", "POST /decide"]},
                )
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    for try_port in (port, 0):
        try:
            server = await asyncio.start_server(_handle, "127.0.0.1", try_port)
        except OSError as e:
            logger.warning(f"Could not bind operator endpoint on port {try_port}: {e}")
            continue
        actual_port = server.sockets[0].getsockname()[1]
        try:
            OPERATOR_PORT_FILE.parent.mkdir(parents=True, exist_ok=True)
            OPERATOR_PORT_FILE.write_text(str(actual_port))
        except OSError:
            pass
        logger.info(f"Operator endpoint listening on http://127.0.0.1:{actual_port}")
        return server
    return None
