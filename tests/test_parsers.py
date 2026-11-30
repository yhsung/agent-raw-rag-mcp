import json
import sqlite3
import pytest
from pathlib import Path

from agent_raw_rag.parsers.claude_parser import ClaudeParser
from agent_raw_rag.parsers.codex_parser import CodexParser
from agent_raw_rag.parsers.opencode_parser import OpenCodeParser
from agent_raw_rag.parsers.omp_parser import OmpParser


def test_claude_parser_incremental(tmp_path: Path):
    parser = ClaudeParser()
    jsonl_file = tmp_path / "claude_test.jsonl"

    events = [
        {"type": "user", "sessionId": "sess-claude-1", "cwd": "/project/foo", "gitBranch": "main", "timestamp": "2026-10-25T10:00:00Z", "message": {"content": "Can you fix the bug?"}},
        {"type": "assistant", "sessionId": "sess-claude-1", "cwd": "/project/foo", "timestamp": "2026-10-25T10:00:05Z", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "bug.py"}}, {"type": "text", "text": "I found the bug."}]}},
    ]
    with open(jsonl_file, "w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")

    turns, offset1, meta = parser.parse_file_incremental(jsonl_file, start_offset=0)
    assert len(turns) == 3  # user, action, assistant
    assert turns[0].role == "user"
    assert turns[0].content == "Can you fix the bug?"
    assert turns[1].role == "action"
    assert "[Read] bug.py" in turns[1].content
    assert turns[2].role == "assistant"
    assert turns[2].content == "I found the bug."
    assert meta.session_id == "sess-claude-1"

    # Append new event
    append_ev = {"type": "user", "sessionId": "sess-claude-1", "timestamp": "2026-10-25T10:01:00Z", "message": {"content": "Great, thanks!"}}
    with open(jsonl_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(append_ev) + "\n")

    new_turns, offset2, _ = parser.parse_file_incremental(jsonl_file, start_offset=offset1)
    assert len(new_turns) == 1
    assert new_turns[0].content == "Great, thanks!"
    assert offset2 > offset1


def test_codex_parser_incremental(tmp_path: Path):
    parser = CodexParser()
    jsonl_file = tmp_path / "codex_test.jsonl"

    events = [
        {"type": "session_meta", "timestamp": "2026-10-25T10:00:00Z", "payload": {"session_id": "codex-1", "cwd": "/project/codex"}},
        {"type": "response_item", "timestamp": "2026-10-25T10:00:02Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Run tests"}]}},
        {"type": "response_item", "timestamp": "2026-10-25T10:00:03Z", "payload": {"type": "function_call", "name": "bash", "arguments": {"command": "pytest"}}},
        {"type": "response_item", "timestamp": "2026-10-25T10:00:05Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "Tests running"}]}},
    ]
    with open(jsonl_file, "w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")

    turns, offset1, meta = parser.parse_file_incremental(jsonl_file, start_offset=0)
    assert len(turns) == 3
    assert turns[0].role == "user"
    assert turns[1].role == "action"
    assert turns[2].role == "assistant"
    assert meta.session_id == "codex-1"


def test_opencode_parser_incremental(tmp_path: Path):
    parser = OpenCodeParser()
    db_file = tmp_path / "opencode_test.db"

    conn = sqlite3.connect(db_file)
    cur = conn.cursor()
    cur.execute("CREATE TABLE session (id text PRIMARY KEY, directory text, title text, time_created integer, time_updated integer);")
    cur.execute("CREATE TABLE message (id text PRIMARY KEY, session_id text, time_created integer, time_updated integer, data text);")
    cur.execute("CREATE TABLE part (id text PRIMARY KEY, message_id text, session_id text, time_created integer, time_updated integer, data text);")

    cur.execute("INSERT INTO session VALUES ('s1', '/path/opencode', 'Title 1', 1000, 2000);")
    cur.execute("INSERT INTO message VALUES ('m1', 's1', 1000, 1000, '{\"role\": \"user\"}');")
    cur.execute("INSERT INTO part VALUES ('p1', 'm1', 's1', 1000, 1000, '{\"type\": \"text\", \"text\": \"Analyze this code\"}');")
    cur.execute("INSERT INTO message VALUES ('m2', 's1', 1500, 1500, '{\"role\": \"assistant\"}');")
    cur.execute("INSERT INTO part VALUES ('p2', 'm2', 's1', 1500, 1500, '{\"type\": \"text\", \"text\": \"Here is analysis\"}');")
    conn.commit()
    conn.close()

    turns, max_updated, metas = parser.parse_db_incremental(db_file, last_time_updated=0)
    assert len(metas) == 1
    assert len(turns) == 2
    assert turns[0].role == "user"
    assert turns[0].content == "Analyze this code"
    assert turns[1].role == "assistant"
    assert max_updated == 2000


def test_omp_parser_incremental(tmp_path: Path):
    parser = OmpParser()
    jsonl_file = tmp_path / "omp_test.jsonl"

    events = [
        {"type": "session", "id": "omp-1", "cwd": "/project/omp", "timestamp": "2026-10-25T10:00:00Z"},
        {"type": "message", "timestamp": "2026-10-25T10:00:01Z", "message": {"role": "user", "content": [{"type": "text", "text": "Check git status"}]}},
        {"type": "message", "timestamp": "2026-10-25T10:00:02Z", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "bash", "input": {"command": "git status"}}, {"type": "text", "text": "Clean working tree"}]}},
    ]
    with open(jsonl_file, "w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")

    turns, offset1, meta = parser.parse_file_incremental(jsonl_file, start_offset=0)
    assert len(turns) == 3
    assert turns[0].role == "user"
    assert turns[1].role == "action"
    assert turns[2].role == "assistant"
    assert meta.session_id == "omp-1"


def test_omp_parser_strips_tool_result_and_internal_roles(tmp_path: Path):
    parser = OmpParser()
    jsonl_file = tmp_path / "omp_noise.jsonl"

    huge_file_output = "\n".join([f"line {i}: sensitive source code" for i in range(200)])
    bash_err_output = "\n".join([f"err line {i}" for i in range(30)])
    events = [
        {"type": "session", "id": "omp-noise-1", "cwd": "/project/strata", "timestamp": "2026-11-30T10:00:00Z"},
        {"type": "message", "timestamp": "2026-11-30T10:00:01Z", "message": {"role": "developer", "content": [{"type": "text", "text": "<system-reminder>incomplete todos</system-reminder>"}]}},
        {"type": "message", "timestamp": "2026-11-30T10:00:01Z", "message": {"role": "custom", "content": "<system-reminder>host registry</system-reminder>"}},
        {"type": "message", "timestamp": "2026-11-30T10:00:02Z", "message": {"role": "user", "content": [{"type": "text", "text": "Fix the build error"}]}},
        {"type": "message", "timestamp": "2026-11-30T10:00:03Z", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "Reading file first"}, {"type": "toolCall", "name": "read", "arguments": {"path": "main.py"}}]}},
        {"type": "message", "timestamp": "2026-11-30T10:00:04Z", "message": {"role": "toolResult", "toolName": "read", "isError": False, "content": [{"type": "text", "text": huge_file_output}]}},
        {"type": "message", "timestamp": "2026-11-30T10:00:05Z", "message": {"role": "assistant", "content": [{"type": "toolCall", "name": "bash", "arguments": {"command": "pytest -q"}}]}},
        {"type": "message", "timestamp": "2026-11-30T10:00:06Z", "message": {"role": "toolResult", "toolName": "bash", "isError": True, "details": {"exitCode": 2}, "content": [{"type": "text", "text": bash_err_output}]}},
        {"type": "message", "timestamp": "2026-11-30T10:00:07Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Build failed with exit 2."}]}},
    ]
    with open(jsonl_file, "w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")

    turns, offset1, meta = parser.parse_file_incremental(jsonl_file, start_offset=0)
    assert offset1 == jsonl_file.stat().st_size
    assert meta.session_id == "omp-noise-1"
    assert [t.role for t in turns] == ["user", "action", "assistant"]
    assert turns[0].content == "Fix the build error"
    assert "[read] main.py" in turns[1].content
    assert "[bash] pytest -q (exit 2)" in turns[1].content
    assert "err line 29" in turns[1].content
    assert "err line 0" not in turns[1].content
    assert turns[2].content == "Build failed with exit 2."
    joined = "\n".join(t.content for t in turns)
    assert "sensitive source code" not in joined
    assert "incomplete todos" not in joined
    assert "host registry" not in joined


def test_codex_parser_skips_guardian_and_strips_internal_wrappers(tmp_path: Path):
    parser = CodexParser()

    guardian_file = tmp_path / "rollout-guardian.jsonl"
    guardian_events = [
        {"type": "session_meta", "timestamp": "2026-11-21T10:00:00Z", "payload": {"id": "guard-1", "cwd": "/proj", "source": {"subagent": {"other": "guardian"}}}},
        {"type": "response_item", "timestamp": "2026-11-21T10:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "The following is the Codex agent history..."}]}},
    ]
    with open(guardian_file, "w", encoding="utf-8") as f:
        for ev in guardian_events:
            f.write(json.dumps(ev) + "\n")

    g_turns, g_offset, g_meta = parser.parse_file_incremental(guardian_file, start_offset=0)
    assert g_turns == []
    assert g_offset == guardian_file.stat().st_size
    assert g_meta.session_id == "guard-1"

    normal_file = tmp_path / "rollout-normal.jsonl"
    wrapped_user = (
        "# AGENTS.md instructions for /proj\n\n<INSTRUCTIONS>\nhuge instructions\n</INSTRUCTIONS>\n"
        "<environment_context><cwd>/proj</cwd></environment_context>\n"
        "<codex_internal_context source=\"goal\">Continue working toward goal</codex_internal_context>\n"
        "Please optimize the MLX batching."
    )
    normal_events = [
        {"type": "session_meta", "timestamp": "2026-11-21T10:00:00Z", "payload": {"id": "codex-real-1", "cwd": "/proj", "source": "cli"}},
        {"type": "response_item", "timestamp": "2026-11-21T10:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": wrapped_user}]}},
        {"type": "response_item", "timestamp": "2026-11-21T10:00:02Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<codex_internal_context source=\"goal\">internal only</codex_internal_context>"}]}},
        {"type": "response_item", "timestamp": "2026-11-21T10:00:03Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "text", "text": "Optimized."}]}},
    ]
    with open(normal_file, "w", encoding="utf-8") as f:
        for ev in normal_events:
            f.write(json.dumps(ev) + "\n")

    n_turns, _, _ = parser.parse_file_incremental(normal_file, start_offset=0)
    assert [t.role for t in n_turns] == ["user", "assistant"]
    assert n_turns[0].content == "Please optimize the MLX batching."
    assert n_turns[1].content == "Optimized."
