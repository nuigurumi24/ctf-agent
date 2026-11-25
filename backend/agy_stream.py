"""Parser for Antigravity CLI (`agy`) --output-format stream-json.

`agy -p "<prompt>" --output-format stream-json` emits newline-delimited JSON,
one object per line, each tagged with an "event" field. Observed schema
(agy 1.5.x, captured from a live run):

    {"event":"init","conversation_id":"...","init":{"model":"...","cwd":"...","tools":[...]}}
    {"event":"step_update","step_update":{"conversation_id":"...","step_index":N,
        "state":"ACTIVE|DONE","step_type":"user_input|agent_response|tool",
        "tool_name":"run_command","tool_info":{"name":"run_command",
            "parameters":{"CommandLine":"..."},"output":"..."},
        "text_delta":"...","usage":{"input_tokens":..,"output_tokens":..,"total_tokens":..}}}
    {"event":"result","result":{"conversation_id":"...","status":"SUCCESS",
        "response":"<final text>","num_turns":N,"usage":{...}}}

This module turns that stream into a single AgyRun summary, tolerant of
blank/garbage lines (which it skips).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field

SHELL_TOOL = "run_command"
SHELL_PARAM = "CommandLine"  # agy's shell tool holds the command here


@dataclass
class AgyToolCall:
    step_index: int
    name: str
    parameters: dict
    output: str | None = None

    @property
    def command(self) -> str | None:
        """The shell command, if this is a run_command call."""
        if self.name == SHELL_TOOL:
            return self.parameters.get(SHELL_PARAM)
        return None


@dataclass
class AgyRun:
    conversation_id: str | None = None
    model: str | None = None
    cwd: str | None = None
    status: str | None = None          # e.g. "SUCCESS"/"ERROR" (from the result event)
    error: str = ""                    # result.error, if the turn failed
    response: str = ""                 # final assistant text (result.response)
    agent_text: str = ""               # concatenated text_delta, fallback for response
    tool_calls: list[AgyToolCall] = field(default_factory=list)
    usage: dict = field(default_factory=dict)  # final usage (input/output/total tokens)
    saw_result: bool = False           # True once a result event arrived

    @property
    def final_text(self) -> str:
        return self.response or self.agent_text

    @property
    def total_tokens(self) -> int:
        return int(self.usage.get("total_tokens", 0) or 0)

    @property
    def input_tokens(self) -> int:
        return int(self.usage.get("input_tokens", 0) or 0)

    @property
    def output_tokens(self) -> int:
        return int(self.usage.get("output_tokens", 0) or 0)

    @property
    def commands(self) -> list[str]:
        """Every shell command the model actually ran, in order."""
        return [tc.command for tc in self.tool_calls if tc.command is not None]


def parse_stream(lines: Iterable[str]) -> AgyRun:
    """Parse agy stream-json lines into an AgyRun. Skips non-JSON lines."""
    run = AgyRun()
    # Track tool calls by step_index so an ACTIVE (args) and DONE (output) event
    # for the same step collapse into one AgyToolCall.
    by_step: dict[int, AgyToolCall] = {}

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue

        event = obj.get("event")
        cid = obj.get("conversation_id")
        if cid and not run.conversation_id:
            run.conversation_id = cid

        if event == "init":
            init = obj.get("init") or {}
            run.model = init.get("model")
            run.cwd = init.get("cwd")

        elif event == "step_update":
            su = obj.get("step_update") or {}
            if su.get("conversation_id") and not run.conversation_id:
                run.conversation_id = su["conversation_id"]
            step_type = su.get("step_type")

            if step_type == "tool":
                idx = su.get("step_index", -1)
                info = su.get("tool_info") or {}
                name = su.get("tool_name") or info.get("name") or "?"
                params = info.get("parameters") or {}
                tc = by_step.get(idx)
                if tc is None:
                    tc = AgyToolCall(step_index=idx, name=name, parameters=params)
                    by_step[idx] = tc
                    run.tool_calls.append(tc)
                else:
                    if name and name != "?":
                        tc.name = name
                    if params:
                        tc.parameters = params
                if "output" in info and info["output"] is not None:
                    tc.output = info["output"]

            elif step_type == "agent_response":
                delta = su.get("text_delta")
                if delta:
                    run.agent_text += delta

            usage = su.get("usage")
            if isinstance(usage, dict) and usage:
                run.usage = usage  # keep the most recent per-step usage as a fallback

        elif event == "result":
            res = obj.get("result") or {}
            run.saw_result = True
            run.status = res.get("status")
            if res.get("error"):
                run.error = res["error"]
            if res.get("response") is not None:
                run.response = res["response"]
            if res.get("conversation_id") and not run.conversation_id:
                run.conversation_id = res["conversation_id"]
            usage = res.get("usage")
            if isinstance(usage, dict) and usage:
                run.usage = usage  # result usage is authoritative (aggregate)

    return run


def parse_text(stdout: str) -> AgyRun:
    """Convenience: parse a whole stdout blob."""
    return parse_stream(stdout.splitlines())
