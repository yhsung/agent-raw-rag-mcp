"""Unit tests for GitHub Copilot CLI incremental parser and ingestion."""

from __future__ import annotations

import json
from pathlib import Path

from agent_raw_rag.cli import IngestionEngine
from agent_raw_rag.config import (
    AppConfig,
    SourceItemConfig,
    SourcesConfig,
    StorageConfig,
)
from agent_raw_rag.parsers.copilot_parser import CopilotParser


def test_copilot_parser_basic_and_noise_stripping(tmp_path: Path):
    sess_dir = tmp_path / "1a6ce342-9d26-480f-910a-ff301dac4c91"
    sess_dir.mkdir(parents=True)
    ws_file = sess_dir / "workspace.yaml"
    ws_file.write_text(
        "id: 1a6ce342-9d26-480f-910a-ff301dac4c91\n"
        "cwd: /Volumes/Samsung980/herdr-worktrees/mai-code-2-eval/github-copilot-3\n"
        "branch: github-copilot-3\n"
        "name: Review PLAN.md and gate0.md\n"
        "created_at: 2026-11-27T22:41:53.435Z\n",
        encoding="utf-8",
    )

    events_file = sess_dir / "events.jsonl"
    huge_file_content = "\n".join(f"line {i}: secret source" for i in range(150))
    events = [
        {
            "type": "session.start",
            "timestamp": "2026-11-27T22:41:53.435Z",
            "data": {
                "sessionId": "1a6ce342-9d26-480f-910a-ff301dac4c91",
                "context": {
                    "cwd": "/Volumes/Samsung980/herdr-worktrees/mai-code-2-eval/github-copilot-3",
                    "branch": "github-copilot-3",
                },
            },
        },
        {
            "type": "system.message",
            "timestamp": "2026-11-27T22:42:00.000Z",
            "data": {"role": "system", "content": "You are the GitHub Copilot CLI"},
        },
        {
            "type": "user.message",
            "timestamp": "2026-11-27T22:42:01.000Z",
            "data": {
                "source": "memory",
                "content": "",
                "transformedContent": "<memories>No applicable memories</memories>",
            },
        },
        {
            "type": "user.message",
            "timestamp": "2026-11-27T22:42:02.000Z",
            "data": {
                "source": "autopilot",
                "content": "",
                "transformedContent": "<system_reminder>Keep going</system_reminder>",
            },
        },
        {
            "type": "user.message",
            "timestamp": "2026-11-27T22:42:05.000Z",
            "data": {
                "content": "Review PLAN.md and run pytest.",
                "transformedContent": "<system_reminder>injected</system_reminder>\nReview PLAN.md and run pytest.",
            },
        },
        {
            "type": "assistant.message",
            "timestamp": "2026-11-27T22:42:06.000Z",
            "data": {
                "content": "",
                "reasoningText": "Checking PLAN.md first.",
                "toolRequests": [{"toolCallId": "call_view_1", "name": "view"}],
            },
        },
        {
            "type": "tool.execution_start",
            "timestamp": "2026-11-27T22:42:07.000Z",
            "data": {
                "toolCallId": "call_view_1",
                "toolName": "view",
                "arguments": {"path": "PLAN.md"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-11-27T22:42:08.000Z",
            "data": {
                "toolCallId": "call_view_1",
                "success": True,
                "result": {"content": huge_file_content},
            },
        },
        {
            "type": "tool.execution_start",
            "timestamp": "2026-11-27T22:42:09.000Z",
            "data": {
                "toolCallId": "call_bash_1",
                "toolName": "bash",
                "arguments": {"command": "pytest -q"},
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-11-27T22:42:10.000Z",
            "data": {
                "toolCallId": "call_bash_1",
                "success": False,
                "error": {
                    "message": "\n".join(f"err line {i}" for i in range(25))
                },
            },
        },
        # Subagent event should be skipped
        {
            "type": "user.message",
            "agentId": "call_subagent_9",
            "timestamp": "2026-11-27T22:42:11.000Z",
            "data": {"content": "Internal subagent prompt to ignore"},
        },
        {
            "type": "assistant.message",
            "agentId": "call_subagent_9",
            "timestamp": "2026-11-27T22:42:12.000Z",
            "data": {"content": "Internal subagent answer to ignore"},
        },
        {
            "type": "human_response.recorded",
            "timestamp": "2026-11-27T22:42:13.000Z",
            "data": {
                "actor": "human_response",
                "response": {
                    "responseKind": "ask_user",
                    "message": "Authorize fake-CLI trial?",
                    "content": {"permission": True},
                },
            },
        },
        {
            "type": "assistant.message",
            "timestamp": "2026-11-27T22:42:15.000Z",
            "data": {
                "content": "Pytest failed; permission approved.",
                "reasoningText": "Summarizing test outcome.",
                "toolRequests": [],
            },
        },
    ]

    with open(events_file, "w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")

    parser = CopilotParser()
    turns, offset, meta = parser.parse_file_incremental(events_file, start_offset=0)

    assert offset == events_file.stat().st_size
    assert meta.agent == "copilot"
    assert meta.session_id == "1a6ce342-9d26-480f-910a-ff301dac4c91"
    assert meta.project_path == "/Volumes/Samsung980/herdr-worktrees/mai-code-2-eval/github-copilot-3"
    assert meta.git_branch == "github-copilot-3"
    assert meta.title == "Review PLAN.md and gate0.md"

    assert [t.role for t in turns] == ["user", "action", "user", "assistant"]
    assert turns[0].content == "Review PLAN.md and run pytest."
    assert "[view] PLAN.md" in turns[1].content
    assert "[bash] pytest -q (exit 1)" in turns[1].content
    assert "err line 24" in turns[1].content
    assert "err line 0" not in turns[1].content  # capped at 15 lines
    assert "[ask_user] Authorize fake-CLI trial?" in turns[2].content
    assert '{"permission": true}' in turns[2].content
    assert "<thinking>" in turns[3].content
    assert "Pytest failed; permission approved." in turns[3].content

    joined = "\n".join(t.content for t in turns)
    assert "secret source" not in joined
    assert "Internal subagent" not in joined
    assert "You are the GitHub Copilot CLI" not in joined


def test_copilot_parser_incremental_and_failsafe(tmp_path: Path):
    sess_dir = tmp_path / "sess-inc"
    sess_dir.mkdir(parents=True)
    (sess_dir / "workspace.yaml").write_text(
        "id: sess-inc\ncwd: /proj/copilot\nbranch: feat-x\n", encoding="utf-8"
    )
    events_file = sess_dir / "events.jsonl"

    ev1 = {
        "type": "user.message",
        "timestamp": "2026-11-28T01:00:00Z",
        "data": {"content": "First prompt"},
    }
    with open(events_file, "w", encoding="utf-8") as f:
        f.write(json.dumps(ev1) + "\n")

    parser = CopilotParser()
    turns1, off1, meta1 = parser.parse_file_incremental(events_file, start_offset=0)
    assert len(turns1) == 1
    assert meta1.project_path == "/proj/copilot"
    assert meta1.git_branch == "feat-x"

    # Append corrupted middle line + incomplete trailing line (no newline)
    ev2 = {
        "type": "assistant.message",
        "timestamp": "2026-11-28T01:00:05Z",
        "data": {"content": "Second response"},
    }
    with open(events_file, "a", encoding="utf-8") as f:
        f.write("{corrupted_json_line\n")
        f.write(json.dumps(ev2) + "\n")
        f.write('{"type": "user.message", "data": {"content": "partial')

    turns2, off2, meta2 = parser.parse_file_incremental(events_file, start_offset=off1)
    assert len(turns2) == 1
    assert turns2[0].content == "Second response"
    assert turns2[0].project_path == "/proj/copilot"
    assert meta2.project_path == "/proj/copilot"
    assert off2 < events_file.stat().st_size  # stopped before partial trailing line

    # Complete the partial line
    with open(events_file, "a", encoding="utf-8") as f:
        f.write('"}} \n')

    turns3, off3, _ = parser.parse_file_incremental(events_file, start_offset=off2)
    assert len(turns3) == 1
    assert turns3[0].content == "partial"
    assert off3 == events_file.stat().st_size


def test_collect_copilot_integration(tmp_path: Path):
    db_file = tmp_path / "raw_rag_copilot.db"
    copilot_dir = tmp_path / "copilot_sessions"
    sess_dir = copilot_dir / "uuid-1"
    sess_dir.mkdir(parents=True)
    (sess_dir / "workspace.yaml").write_text(
        "id: uuid-1\ncwd: /proj/app\nbranch: main\n", encoding="utf-8"
    )
    (sess_dir / "events.jsonl").write_text(
        json.dumps(
            {
                "type": "user.message",
                "timestamp": "2026-11-28T02:00:00Z",
                "data": {"content": "How does caching work?"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = AppConfig(
        storage=StorageConfig(sqlite_path=str(db_file)),
        sources=SourcesConfig(
            claude_code=SourceItemConfig(enabled=False, path=""),
            codex=SourceItemConfig(enabled=False, path=""),
            opencode=SourceItemConfig(enabled=False, path=""),
            oh_my_pi=SourceItemConfig(enabled=False, path=""),
            antigravity=SourceItemConfig(enabled=False, path=""),
            copilot=SourceItemConfig(enabled=True, path=str(copilot_dir)),
        ),
    )
    engine = IngestionEngine(cfg)
    updates, stats = engine.collect_copilot()

    assert stats.sessions_scanned == 1
    assert stats.new_sessions == 1
    assert stats.new_turns == 1
    assert len(updates) == 1
    assert updates[0].agent == "copilot"
    assert updates[0].meta.project_path == "/proj/app"
