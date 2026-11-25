"""Tests for the WriteUp generator."""

from __future__ import annotations

import json
from dataclasses import dataclass

from backend.writeup import build_writeup, save_writeup


@dataclass
class _Meta:
    name: str = "Baby RSA"
    category: str = "crypto"
    value: int = 100
    description: str = "Decrypt the message."


@dataclass
class _Result:
    findings_summary: str = "Factored n with Fermat; recovered d; decrypted."
    step_count: int = 7


def _write_trace(tmp_path):
    p = tmp_path / "trace.jsonl"
    p.write_text(
        "\n".join([
            json.dumps({"type": "tool_call", "tool": "run_command",
                        "args": json.dumps({"CommandLine": "python solve.py"}), "step": 1}),
            json.dumps({"type": "tool_result", "tool": "run_command", "result": "flag{x}", "step": 1}),
            json.dumps({"type": "tool_call", "tool": "Bash",
                        "args": json.dumps({"command": "echo done"}), "step": 2}),
        ]),
        encoding="utf-8",
    )
    return str(p)


def test_build_writeup_contains_core_sections(tmp_path):
    md = build_writeup(_Meta(), "flag{abc}", "agy/gemini-3.8-flash-medium", _Result(),
                       _write_trace(tmp_path))
    assert "# Baby RSA" in md
    assert "flag{abc}" in md
    assert "agy/gemini-3.8-flash-medium" in md
    assert "crypto" in md
    assert "## Approach" in md and "Fermat" in md
    # commands extracted from the trace (both arg shapes)
    assert "python solve.py" in md
    assert "echo done" in md


def test_build_writeup_without_trace(tmp_path):
    md = build_writeup(_Meta(), "flag{x}", "m1", _Result(), trace_path=None)
    assert "## Steps" not in md  # no trace -> no steps section
    assert "flag{x}" in md


def test_save_writeup_sanitizes_name(tmp_path):
    path = save_writeup("web/../evil name", "# hi", out_dir=str(tmp_path))
    assert path.endswith(".md")
    from pathlib import Path
    assert Path(path).parent == tmp_path  # stayed inside out_dir
    assert Path(path).read_text(encoding="utf-8") == "# hi"
