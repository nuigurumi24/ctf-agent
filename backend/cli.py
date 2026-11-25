"""Click CLI entry point."""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

import click
from rich.console import Console
from rich.markup import escape

from backend.config import Settings
from backend.models import DEFAULT_MODELS

console = Console()


def _setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("botocore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("aiodocker").setLevel(logging.WARNING)
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)-8s %(message)s", datefmt="%X"))
    logging.basicConfig(level=level, handlers=[handler], force=True)


@click.command()
@click.option("--ctfd-url", default=None, help="CTFd URL (overrides .env)")
@click.option("--ctfd-token", default=None, help="CTFd API token (overrides .env)")
@click.option("--image", default="ctf-sandbox", help="Docker sandbox image name")
@click.option("--models", multiple=True, help="Model specs (default: all configured)")
@click.option("--challenge", default=None, help="Solve a single challenge directory")
@click.option("--challenges-dir", default="challenges", help="Directory for challenge files")
@click.option("--no-submit", is_flag=True, help="Dry run — don't submit flags")
@click.option("--local", is_flag=True, help="Local mode — read challenges from disk, do not submit to CTFd")
@click.option("--coordinator-model", default=None, help="Model for coordinator (default: claude-opus-4-6)")
@click.option("--coordinator", default="none", type=click.Choice(["none", "claude", "codex"]),
              help="Coordinator backend (none = rule-based, no LLM cost)")
@click.option("--max-challenges", default=None, type=int,
              help="Max challenges solved concurrently (default: settings, 4)")
@click.option("--msg-port", default=9400, type=int, help="Operator endpoint port (falls back to a free port)")
@click.option("--submit-mode", default=None, type=click.Choice(["manual", "auto", "first_auto"]),
              help="first_auto (default) = each model's 1st flag auto, 2nd+ via ctf-approve; "
                   "manual = approve every flag; auto = submit all directly")
@click.option("--budget", default=None, type=float, help="Total budget in USD (default: settings, 20)")
@click.option("--budget-per-challenge", default=None, type=float,
              help="Per-challenge budget in USD (default: settings, 0.8)")
@click.option("--skip", "skip", multiple=True, help="Challenge name to never auto-spawn (repeatable)")
@click.option("-v", "--verbose", is_flag=True, help="Verbose logging")
def main(
    ctfd_url: str | None,
    ctfd_token: str | None,
    image: str,
    models: tuple[str, ...],
    challenge: str | None,
    challenges_dir: str,
    no_submit: bool,
    local: bool,
    coordinator_model: str | None,
    coordinator: str,
    max_challenges: int | None,
    msg_port: int,
    submit_mode: str | None,
    budget: float | None,
    budget_per_challenge: float | None,
    skip: tuple[str, ...],
    verbose: bool,
) -> None:
    """CTF Agent — multi-model solver swarm.

    Run without --challenge to start the full coordinator (Ctrl+C to stop).
    """
    _setup_logging(verbose)

    settings = Settings(sandbox_image=image)
    if ctfd_url:
        settings.ctfd_url = ctfd_url
    if ctfd_token:
        settings.ctfd_token = ctfd_token
    if max_challenges is not None:
        settings.max_concurrent_challenges = max_challenges
    max_challenges = settings.max_concurrent_challenges
    if local:
        settings.local_mode = True
    if submit_mode:
        settings.submit_mode = submit_mode
    elif settings.local_mode:
        settings.submit_mode = "auto"  # local mode only writes flag.txt
    if budget is not None:
        settings.budget_total_usd = budget
    if budget_per_challenge is not None:
        settings.budget_per_challenge_usd = budget_per_challenge
    if skip:
        settings.skip_challenges = [*settings.skip_challenges, *skip]

    model_specs = list(models) if models else list(DEFAULT_MODELS)

    console.print("[bold]CTF Agent v2[/bold]")
    if settings.local_mode:
        console.print(f"  CTFd: {settings.ctfd_url} (Bypassed - Local Mode)")
    else:
        console.print(f"  CTFd: {settings.ctfd_url}")
    console.print(f"  Models: {', '.join(model_specs)}")
    console.print(f"  Image: {settings.sandbox_image}")
    console.print(f"  Max challenges: {max_challenges}")
    console.print(
        f"  Budget: ${settings.budget_total_usd:.2f} total / "
        f"${settings.budget_per_challenge_usd:.2f} per challenge"
    )
    console.print(f"  Submit mode: {settings.submit_mode}" + ("  (DRY RUN)" if no_submit else ""))
    console.print()

    if challenge:
        asyncio.run(_run_single(settings, challenge, model_specs, no_submit, max_challenges, msg_port))
    else:
        asyncio.run(_run_coordinator(settings, model_specs, challenges_dir, no_submit, coordinator_model, coordinator, max_challenges, msg_port))


async def _run_single(
    settings: Settings,
    challenge_dir: str,
    model_specs: list[str],
    no_submit: bool,
    max_challenges: int,
    msg_port: int = 9400,
) -> None:
    """Run a single challenge with a swarm."""
    from backend.agents.coordinator_loop import start_operator_server
    from backend.agents.swarm import ChallengeSwarm
    from backend.cost_tracker import CostTracker
    from backend.ctfd import CTFdClient
    from backend.prompts import ChallengeMeta
    from backend.sandbox import cleanup_orphan_containers, configure_semaphore

    max_containers = max_challenges * len(model_specs)
    configure_semaphore(max_containers)
    await cleanup_orphan_containers()

    challenge_path = Path(challenge_dir)
    meta_path = challenge_path / "metadata.yml"
    if not meta_path.exists():
        console.print(f"[red]No metadata.yml found in {challenge_dir}[/red]")
        sys.exit(1)

    meta = ChallengeMeta.from_yaml(meta_path)
    console.print(f"[bold]Challenge:[/bold] {meta.name} ({meta.category}, {meta.value} pts)")

    ctfd = CTFdClient(
        base_url=settings.ctfd_url,
        token=settings.ctfd_token,
        username=settings.ctfd_user,
        password=settings.ctfd_pass,
        local_mode=settings.local_mode,
        challenges_root=str(challenge_path.parent),
    )
    cost_tracker = CostTracker()

    swarm = ChallengeSwarm(
        challenge_dir=str(challenge_path),
        meta=meta,
        ctfd=ctfd,
        cost_tracker=cost_tracker,
        settings=settings,
        model_specs=model_specs,
        no_submit=no_submit,
    )

    operator_server = None
    if settings.submit_mode in ("manual", "first_auto") and not no_submit:
        operator_server = await start_operator_server(None, msg_port)

    try:
        result = await swarm.run()
        from backend.solver_base import FLAG_FOUND
        if result and result.status == FLAG_FOUND:
            console.print(f"\n[bold green]FLAG FOUND:[/bold green] {result.flag}")
        else:
            console.print("\n[bold red]No flag found.[/bold red]")

        console.print("\n[bold]Cost Summary:[/bold]")
        for agent_name in cost_tracker.by_agent:
            console.print(f"  {agent_name}: {cost_tracker.format_usage(agent_name)}")
        console.print(f"  [bold]Total: ${cost_tracker.total_cost_usd:.2f}[/bold]")
    finally:
        if operator_server:
            operator_server.close()
        await ctfd.close()


async def _run_coordinator(
    settings: Settings,
    model_specs: list[str],
    challenges_dir: str,
    no_submit: bool,
    coordinator_model: str | None,
    coordinator_backend: str,
    max_challenges: int,
    msg_port: int = 0,
) -> None:
    """Run the full coordinator (continuous until Ctrl+C)."""
    from backend.sandbox import cleanup_orphan_containers, configure_semaphore

    max_containers = max_challenges * len(model_specs)
    configure_semaphore(max_containers)
    await cleanup_orphan_containers()
    console.print(f"[bold]Starting coordinator ({coordinator_backend}, Ctrl+C to stop)...[/bold]\n")

    if coordinator_backend == "none":
        from backend.agents.null_coordinator import run_null_coordinator
        results = await run_null_coordinator(
            settings=settings,
            model_specs=model_specs,
            challenges_root=challenges_dir,
            no_submit=no_submit,
            msg_port=msg_port,
        )
    elif coordinator_backend == "codex":
        from backend.agents.codex_coordinator import run_codex_coordinator
        results = await run_codex_coordinator(
            settings=settings,
            model_specs=model_specs,
            challenges_root=challenges_dir,
            no_submit=no_submit,
            coordinator_model=coordinator_model,
            msg_port=msg_port,
        )
    else:
        from backend.agents.claude_coordinator import run_claude_coordinator
        results = await run_claude_coordinator(
            settings=settings,
            model_specs=model_specs,
            challenges_root=challenges_dir,
            no_submit=no_submit,
            coordinator_model=coordinator_model,
            msg_port=msg_port,
        )

    console.print("\n[bold]Final Results:[/bold]")
    for challenge, data in results.get("results", {}).items():
        console.print(f"  {challenge}: {data.get('flag', 'no flag')}")
    console.print(f"\n[bold]Total cost: ${results.get('total_cost_usd', 0):.2f}[/bold]")


def _operator_port(port: int | None) -> int:
    if port:
        return port
    try:
        return int(Path("logs/operator_port").read_text().strip())
    except (OSError, ValueError):
        return 9400


def _operator_call(method: str, path: str, port: int | None, host: str, payload: dict | None = None) -> dict:
    import json
    import urllib.error
    import urllib.request

    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"http://{host}:{_operator_port(port)}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read() or b"{}")
    except Exception as e:
        console.print(f"[red]Failed:[/red] {e}")
        console.print("Is ctf-solve running?")
        sys.exit(1)


@click.command()
@click.argument("message")
@click.option("--port", default=None, type=int, help="Operator port (default: logs/operator_port, else 9400)")
@click.option("--host", default="127.0.0.1", help="Coordinator host")
def msg(message: str, port: int | None, host: str) -> None:
    """Send a message to the running coordinator."""
    data = _operator_call("POST", "/msg", port, host, {"message": message})
    if data.get("ok"):
        console.print(f"[green]Sent:[/green] {data.get('queued', message[:200])}")
    else:
        console.print(f"[red]Error:[/red] {data.get('error')}")


@click.command()
@click.argument("candidate_id", required=False, type=int)
@click.argument("decision", required=False, type=click.Choice(["submit", "correct", "reject"]))
@click.argument("note", required=False, nargs=-1)
@click.option("--port", default=None, type=int, help="Operator port (default: logs/operator_port, else 9400)")
@click.option("--host", default="127.0.0.1")
def approve(candidate_id: int | None, decision: str | None, note: tuple[str, ...], port: int | None, host: str) -> None:
    """Review flag candidates (manual submit mode).

    \b
    ctf-approve                      list pending candidates
    ctf-approve 3 submit             let the agent submit #3 to CTFd
    ctf-approve 3 correct            you submitted #3 yourself and it was accepted
    ctf-approve 3 reject [note...]   reject #3 (the note is passed to the solver)
    """
    if candidate_id is None or decision is None:
        pending = _operator_call("GET", "/pending", port, host).get("pending", [])
        if not pending:
            console.print("No pending flag candidates.")
            return
        for c in pending:
            console.print(
                f"[bold]#{c['id']}[/bold] [cyan]{escape(c['challenge'])}[/cyan]  {escape(c['flag'])}"
                f"  [dim]({escape(c['model'])}, waiting {c['waiting_s']}s)[/dim]"
            )
        return
    data = _operator_call(
        "POST", "/decide", port, host, {"id": candidate_id, "decision": decision, "note": " ".join(note)}
    )
    if data.get("result"):
        console.print(data["result"], markup=False)
    else:
        console.print(f"Error: {data.get('error')}", style="red", markup=False)


if __name__ == "__main__":
    main()
