"""Tests for the agy stream-json parser, using lines captured from a live
`agy -p ... --output-format stream-json` run (agy 1.5.x)."""

from __future__ import annotations

from backend.agy_stream import parse_stream, parse_text

# Real lines captured from the spike (in-container run_command spike).
CAPTURED = [
    '{"event":"init","conversation_id":"f3884a33-8caf-4166-bef1-c2c51b36a0d3","init":{"model":"gemini-3.8-flash-low","cwd":"/tmp/agy-spike","tools":["ask_permission","run_command"]}}',
    '{"event":"step_update","step_update":{"conversation_id":"f3884a33-8caf-4166-bef1-c2c51b36a0d3","step_index":0,"state":"DONE","step_type":"user_input"}}',
    '{"event":"step_update","step_update":{"conversation_id":"f3884a33-8caf-4166-bef1-c2c51b36a0d3","step_index":2,"state":"ACTIVE","step_type":"tool","tool_name":"run_command","tool_info":{"name":"run_command","parameters":{"CommandLine":"echo HELLO_SPIKE_123"}}}}',
    '{"event":"step_update","step_update":{"conversation_id":"f3884a33-8caf-4166-bef1-c2c51b36a0d3","step_index":2,"state":"DONE","step_type":"tool","tool_name":"run_command","tool_info":{"name":"run_command","parameters":{"CommandLine":"echo HELLO_SPIKE_123"},"output":"Command output:\\nHELLO_SPIKE_123\\n"}}}',
    '{"event":"step_update","step_update":{"conversation_id":"f3884a33-8caf-4166-bef1-c2c51b36a0d3","step_index":3,"state":"ACTIVE","step_type":"agent_response","text_delta":"The output "}}',
    '{"event":"step_update","step_update":{"conversation_id":"f3884a33-8caf-4166-bef1-c2c51b36a0d3","step_index":3,"state":"ACTIVE","step_type":"agent_response","text_delta":"is HELLO_SPIKE_123"}}',
    '{"event":"result","result":{"conversation_id":"f3884a33-8caf-4166-bef1-c2c51b36a0d3","status":"SUCCESS","response":"The output is HELLO_SPIKE_123","num_turns":1,"usage":{"input_tokens":10935,"output_tokens":65,"thinking_tokens":0,"cache_read_tokens":6715,"total_tokens":11000}}}',
]


def test_parses_core_fields():
    run = parse_stream(CAPTURED)
    assert run.conversation_id == "f3884a33-8caf-4166-bef1-c2c51b36a0d3"
    assert run.model == "gemini-3.8-flash-low"
    assert run.cwd == "/tmp/agy-spike"
    assert run.status == "SUCCESS"
    assert run.saw_result
    assert run.response == "The output is HELLO_SPIKE_123"


def test_tool_call_collapsed_with_output_and_command():
    run = parse_stream(CAPTURED)
    assert len(run.tool_calls) == 1  # ACTIVE + DONE for step 2 collapse into one
    tc = run.tool_calls[0]
    assert tc.name == "run_command"
    assert tc.command == "echo HELLO_SPIKE_123"
    assert tc.output and "HELLO_SPIKE_123" in tc.output
    assert run.commands == ["echo HELLO_SPIKE_123"]


def test_usage_from_result_is_authoritative():
    run = parse_stream(CAPTURED)
    assert run.total_tokens == 11000
    assert run.input_tokens == 10935
    assert run.output_tokens == 65


def test_agent_text_fallback_when_no_result_response():
    # Drop the result event — final_text should fall back to concatenated deltas.
    run = parse_stream(CAPTURED[:-1])
    assert not run.saw_result
    assert run.response == ""
    assert run.agent_text == "The output is HELLO_SPIKE_123"
    assert run.final_text == "The output is HELLO_SPIKE_123"


def test_skips_blank_and_garbage_lines():
    noisy = ["", "   ", "not json at all", "{bad json", CAPTURED[0], CAPTURED[-1]]
    run = parse_stream(noisy)
    assert run.conversation_id == "f3884a33-8caf-4166-bef1-c2c51b36a0d3"
    assert run.status == "SUCCESS"


def test_parse_text_blob():
    run = parse_text("\n".join(CAPTURED))
    assert run.status == "SUCCESS" and run.commands == ["echo HELLO_SPIKE_123"]
