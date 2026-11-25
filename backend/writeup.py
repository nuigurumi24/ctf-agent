"""Generate a Markdown WriteUp when a challenge is solved and its flag confirmed.

Deterministic (no extra model call / no quota): assembled from the challenge
metadata, the confirmed flag, and the winning solver's trace (the commands it
ran and its final findings summary).
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def _steps_from_trace(trace_path: str, limit: int = 80) -> list[tuple[str, str]]:
    """Extract (tool, command/args) pairs from a solver JSONL trace."""
    steps: list[tuple[str, str]] = []
    try:
        text = Path(trace_path).read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, OSError):
        return steps
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if d.get("type") != "tool_call":
            continue
        tool = d.get("tool", "?")
        args = d.get("args", "")
        cmd = None
        try:
            parsed = json.loads(args) if isinstance(args, str) else args
            if isinstance(parsed, dict):
                cmd = parsed.get("command") or parsed.get("CommandLine") or parsed.get("cmd")
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
        steps.append((tool, cmd if cmd else (args if isinstance(args, str) else str(args))))
        if len(steps) >= limit:
            break
    return steps


def build_writeup(meta, flag: str, model_spec: str, result, trace_path: str | None = None) -> str:
    """Build a Markdown writeup string from the solve."""
    name = getattr(meta, "name", "Unknown")
    lines: list[str] = [
        f"# {name}",
        "",
        f"- **Category:** {getattr(meta, 'category', '') or '?'}",
        f"- **Points:** {getattr(meta, 'value', 0) or '?'}",
        f"- **Solved by:** `{model_spec}`",
        f"- **Steps:** {getattr(result, 'step_count', 0)}",
        f"- **Date:** {time.strftime('%Y-%m-%d %H:%M:%S %z')}",
        "",
        "## Flag",
        "```",
        (flag or "").strip(),
        "```",
        "",
    ]

    desc = (getattr(meta, "description", "") or "").strip()
    if desc:
        lines += ["## Challenge", desc, ""]

    summary = (getattr(result, "findings_summary", "") or "").strip()
    if summary:
        lines += ["## Approach", summary, ""]

    if trace_path:
        steps = _steps_from_trace(trace_path)
        if steps:
            lines.append("## Steps")
            for tool, cmd in steps:
                c = (cmd or "").strip().replace("\n", " ")
                if len(c) > 300:
                    c = c[:300] + " …"
                lines.append(f"- `{tool}`: `{c}`" if c else f"- `{tool}`")
            lines.append("")

    lines.append("_Generated automatically from the solver trace._")
    return "\n".join(lines)


def save_writeup(challenge_name: str, content: str, out_dir: str = "writeups") -> str:
    """Write the writeup to <out_dir>/<safe-name>.md and return the path."""
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in challenge_name)[:80] or "challenge"
    path = d / f"{safe}.md"
    path.write_text(content, encoding="utf-8")
    return str(path)
