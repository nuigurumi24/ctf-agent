"""Drive the Antigravity CLI (`agy`) inside a Docker sandbox and parse its output.

Design (validated by spike): `agy` is a self-contained Linux binary plus a
file-based credential store. We mount the binary read-only and the host agy
config dir **read-only** as a seed, then copy it to a writable HOME *inside the
container as root* and run

    agy -p "<prompt>" --output-format stream-json --dangerously-skip-permissions
        --model <model> --print-timeout <N>s [--conversation <id>]

inside the container via `docker exec`. The model's `run_command` tool then
executes natively in the same container — full isolation, no command rewriting.

Why copy inside the container instead of on the host:
- agy runs as root in the container and writes session state back into its config
  dir; copying on the host as the normal user cannot read those root-owned files,
  so the copy would miss credentials and auth would fail.
- The seed mount is read-only, so a container run never pollutes the host dir.
- Each container gets its own writable copy, so concurrent solvers never race on
  agy's shared state (logs, conversation DBs, presence locks).
"""

from __future__ import annotations

import logging
import shlex
from pathlib import Path

from backend.agy_stream import AgyRun, parse_text

logger = logging.getLogger(__name__)

# Default host locations (WSL). Override via settings if they ever move.
DEFAULT_AGY_BIN = str(Path("~/.local/bin/agy").expanduser())
DEFAULT_AGY_CONFIG = str(Path("~/.gemini/antigravity-cli").expanduser())

CONTAINER_HOME = "/root"
CONTAINER_CONFIG = f"{CONTAINER_HOME}/.gemini/antigravity-cli"
CONTAINER_AGY_BIN = "/usr/local/bin/agy"
SEED_MOUNT = "/agy-seed"
TOKEN_FILE = "antigravity-oauth-token"

# Run once per container (as root) to materialize a private, writable agy HOME
# from the read-only seed. `cp -a` as root reads even root-owned session files.
SEED_COMMAND = (
    f"mkdir -p {CONTAINER_CONFIG} && cp -a {SEED_MOUNT}/. {CONTAINER_CONFIG}/ "
    f"&& test -f {CONTAINER_CONFIG}/{TOKEN_FILE}"
)


def agy_sandbox_mounts(
    config_dir: str = DEFAULT_AGY_CONFIG,
    agy_bin: str = DEFAULT_AGY_BIN,
    include_ca_certs: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """Binds + env to pass to DockerSandbox so `agy` can run inside it.

    Mounts the agy binary and the host config dir (read-only seed). The caller
    must run SEED_COMMAND (seed_agy_home) once after the container starts.

    include_ca_certs: mount the host CA bundle too, for a minimal base image that
    lacks one. The real ctf-sandbox image already ships ca-certificates.
    """
    if not Path(agy_bin).exists():
        raise FileNotFoundError(f"agy binary not found: {agy_bin}")
    if not Path(config_dir).is_dir():
        raise FileNotFoundError(
            f"agy config dir not found: {config_dir} — run `agy` once in WSL to sign in."
        )
    binds = [
        f"{agy_bin}:{CONTAINER_AGY_BIN}:ro",
        f"{config_dir}:{SEED_MOUNT}:ro",
    ]
    if include_ca_certs:
        binds.append("/etc/ssl/certs:/etc/ssl/certs:ro")
    env = {"HOME": CONTAINER_HOME}
    return binds, env


async def seed_agy_home(sandbox) -> None:
    """Materialize the writable agy HOME inside the container (run once at start)."""
    res = await sandbox.exec(SEED_COMMAND, timeout_s=60)
    if res.exit_code != 0:
        raise RuntimeError(
            f"Failed to seed agy home in container (exit {res.exit_code}): "
            f"{(res.stderr or res.stdout or '').strip()[:300]}"
        )


def build_agy_argv(prompt: str, model: str, *, conversation_id: str | None, timeout_s: int) -> list[str]:
    argv = [
        "agy", "-p", prompt,
        "--output-format", "stream-json",
        "--dangerously-skip-permissions",
        "--model", model,
        "--print-timeout", f"{int(timeout_s)}s",
    ]
    if conversation_id:
        argv += ["--conversation", conversation_id]
    return argv


async def run_agy_turn(
    sandbox,
    prompt: str,
    *,
    model: str,
    conversation_id: str | None = None,
    timeout_s: int = 600,
) -> AgyRun:
    """Run one `agy` turn inside an already-seeded sandbox and parse the stream.

    seed_agy_home() must have been called once on this sandbox first. Resuming a
    prior turn (bump) is done by passing the previous run's conversation_id.
    """
    argv = build_agy_argv(prompt, model, conversation_id=conversation_id, timeout_s=timeout_s)
    cmd = " ".join(shlex.quote(a) for a in argv)
    # sandbox.exec wraps with its own `timeout`; give it margin over agy's.
    res = await sandbox.exec(cmd, timeout_s=int(timeout_s) + 60)
    run = parse_text(res.stdout)
    if not run.saw_result:
        logger.warning(
            "agy turn produced no result event (exit=%s). stderr tail: %s",
            res.exit_code, (res.stderr or "")[-300:],
        )
    return run
