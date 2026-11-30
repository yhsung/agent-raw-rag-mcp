"""Incremental parser for Oh My Pi (omp/pi) session logs (~/.omp/agent/sessions/<slug>/*.jsonl)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import logging

from ..models import NormalizedTurn, SessionMetadata
from .sanitizer import DeterministicSanitizer

logger = logging.getLogger(__name__)


def _parse_iso_time(ts_val: Any) -> Optional[datetime]:
    if not ts_val:
        return None
    if isinstance(ts_val, (int, float)):
        if ts_val > 1e11:
            return datetime.fromtimestamp(ts_val / 1000.0)
        return datetime.fromtimestamp(ts_val)
    if isinstance(ts_val, str):
        try:
            return datetime.fromisoformat(ts_val.replace("Z", "+00:00"))
        except Exception:
            pass
    return None


class OmpParser:
    def __init__(self, sanitizer: Optional[DeterministicSanitizer] = None):
        self.sanitizer = sanitizer or DeterministicSanitizer()

    def _attach_bash_error_tail(
        self,
        pending_actions: List[str],
        output_text: str,
        exit_code: int,
    ) -> None:
        if not pending_actions:
            return
        last_act = pending_actions[-1]
        if "[bash]" not in last_act.lower():
            return
        if last_act.endswith(" (exit 0)"):
            last_act = last_act[:-9] + f" (exit {exit_code})"
        else:
            last_act += f" (exit {exit_code})"
        tail_n = self.sanitizer.config.failed_bash_tail_lines
        lines = output_text.strip().splitlines()
        if lines and tail_n > 0:
            err_tail = "\n  | ".join(lines[-tail_n:])
            last_act += f"\n  | Error Tail:\n  | {err_tail}"
        pending_actions[-1] = last_act

    def parse_file_incremental(
        self,
        file_path: Path | str,
        start_offset: int = 0,
    ) -> Tuple[List[NormalizedTurn], int, SessionMetadata]:
        path = Path(file_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"OMP session file not found: {path}")

        file_size = path.stat().st_size
        if start_offset >= file_size:
            meta = SessionMetadata(session_id=path.stem, agent="omp", project_path="")
            return [], start_offset, meta

        session_id = path.stem
        project_path = ""
        git_branch = ""
        first_timestamp: Optional[datetime] = None

        new_turns: List[NormalizedTurn] = []
        current_offset = start_offset
        pending_actions: List[str] = []
        ts: Optional[datetime] = None

        with open(path, "r", encoding="utf-8", errors="replace") as f:
            if start_offset > 0:
                f.seek(start_offset)

            while True:
                line_start_pos = f.tell()
                line = f.readline()
                if not line:
                    break

                # If incomplete trailing line at EOF, roll back offset for next retry
                if not line.endswith("\n"):
                    current_size = path.stat().st_size
                    if f.tell() >= current_size:
                        f.seek(line_start_pos)
                        current_offset = line_start_pos
                        break

                stripped = line.strip()
                if not stripped:
                    current_offset = f.tell()
                    continue

                try:
                    event = json.loads(stripped)
                    current_offset = f.tell()
                except json.JSONDecodeError as jde:
                    current_size = path.stat().st_size
                    if f.tell() >= current_size:
                        f.seek(line_start_pos)
                        current_offset = line_start_pos
                        break
                    logger.warning(
                        "Malformed JSON in %s at %d: %s. Skipping line.",
                        path,
                        line_start_pos,
                        jde,
                    )
                    current_offset = f.tell()
                    continue

                ts = _parse_iso_time(event.get("timestamp"))
                if ts and first_timestamp is None:
                    first_timestamp = ts

                ev_type = event.get("type")

                if ev_type == "session":
                    sid = event.get("id")
                    if sid:
                        session_id = sid
                    cwd = event.get("cwd")
                    if cwd and not project_path:
                        project_path = cwd
                    branch = event.get("branch")
                    if branch:
                        git_branch = branch

                elif ev_type == "message":
                    msg_obj = event.get("message", {})
                    if not isinstance(msg_obj, dict):
                        continue
                    role = msg_obj.get("role", "")
                    content_list = msg_obj.get("content", [])
                    if isinstance(content_list, str):
                        content_list = [{"type": "text", "text": content_list}]
                    elif not isinstance(content_list, list):
                        content_list = []

                    if role == "user":
                        user_texts: List[str] = []
                        for block in content_list:
                            if not isinstance(block, dict):
                                continue
                            if block.get("type") == "text":
                                user_texts.append(block.get("text", ""))
                        combined_user = "\n".join(user_texts).strip()
                        sanitized = self.sanitizer.sanitize_user_message(combined_user)
                        if sanitized:
                            if pending_actions:
                                merged = self.sanitizer.merge_actions(pending_actions)
                                new_turns.append(
                                    NormalizedTurn(
                                        agent="omp",
                                        session_id=session_id,
                                        turn_index=len(new_turns),
                                        role="action",
                                        content=merged,
                                        timestamp=ts or datetime.now(),
                                        project_path=project_path,
                                        git_branch=git_branch,
                                    )
                                )
                                pending_actions = []
                            new_turns.append(
                                NormalizedTurn(
                                    agent="omp",
                                    session_id=session_id,
                                    turn_index=len(new_turns),
                                    role="user",
                                    content=sanitized,
                                    timestamp=ts or datetime.now(),
                                    project_path=project_path,
                                    git_branch=git_branch,
                                )
                            )

                    elif role == "assistant":
                        asst_texts: List[str] = []
                        thinking_texts: List[str] = []
                        has_tool_call = False

                        for block in content_list:
                            if not isinstance(block, dict):
                                continue
                            b_type = block.get("type")
                            if b_type == "text":
                                asst_texts.append(block.get("text", ""))
                            elif b_type in ("thinking", "thought"):
                                t_val = block.get("thinking") or block.get("text", "")
                                thinking_texts.append(
                                    self.sanitizer.sanitize_thinking(t_val)
                                )
                            elif b_type in ("tool_use", "toolUse", "tool_call", "toolCall"):
                                has_tool_call = True
                                t_name = block.get("name") or block.get("tool", "Tool")
                                t_input = (
                                    block.get("input")
                                    or block.get("args")
                                    or block.get("arguments")
                                    or {}
                                )
                                if isinstance(t_input, str):
                                    try:
                                        t_input = json.loads(t_input)
                                    except Exception:
                                        pass
                                act = self.sanitizer.sanitize_tool_action(t_name, t_input)
                                pending_actions.append(act)

                        asst_clean = "\n".join(asst_texts).strip()
                        think_clean = "\n".join(thinking_texts).strip()
                        if asst_clean or (think_clean and not has_tool_call):
                            if pending_actions:
                                merged = self.sanitizer.merge_actions(pending_actions)
                                new_turns.append(
                                    NormalizedTurn(
                                        agent="omp",
                                        session_id=session_id,
                                        turn_index=len(new_turns),
                                        role="action",
                                        content=merged,
                                        timestamp=ts or datetime.now(),
                                        project_path=project_path,
                                        git_branch=git_branch,
                                    )
                                )
                                pending_actions = []

                            combined_asst = asst_clean
                            if think_clean:
                                if combined_asst:
                                    combined_asst = f"<thinking>\n{think_clean}\n</thinking>\n\n{combined_asst}"
                                else:
                                    combined_asst = f"<thinking>\n{think_clean}\n</thinking>"

                            if combined_asst:
                                new_turns.append(
                                    NormalizedTurn(
                                        agent="omp",
                                        session_id=session_id,
                                        turn_index=len(new_turns),
                                        role="assistant",
                                        content=combined_asst,
                                        timestamp=ts or datetime.now(),
                                        project_path=project_path,
                                        git_branch=git_branch,
                                    )
                                )

                    elif role in ("toolResult", "tool_result"):
                        details = msg_obj.get("details") if isinstance(msg_obj.get("details"), dict) else {}
                        exit_code = details.get("exitCode")
                        is_error = bool(msg_obj.get("isError")) or (
                            isinstance(exit_code, int) and exit_code != 0
                        )
                        if is_error and pending_actions:
                            err_parts: List[str] = []
                            for block in content_list:
                                if isinstance(block, dict) and block.get("type") == "text":
                                    err_parts.append(str(block.get("text", "")))
                                elif isinstance(block, str):
                                    err_parts.append(block)
                            code_val = exit_code if isinstance(exit_code, int) and exit_code != 0 else 1
                            self._attach_bash_error_tail(
                                pending_actions,
                                "\n".join(err_parts),
                                code_val,
                            )

                    # Other internal roles (developer, custom, system, etc.) are intentionally skipped

                elif ev_type in ("toolResult", "tool_result"):
                    out = event.get("output") or event.get("result", "")
                    code = event.get("exitCode", 0)
                    if pending_actions and isinstance(code, int) and code != 0:
                        self._attach_bash_error_tail(pending_actions, str(out), code)

        if pending_actions:
            merged = self.sanitizer.merge_actions(pending_actions)
            new_turns.append(
                NormalizedTurn(
                    agent="omp",
                    session_id=session_id,
                    turn_index=len(new_turns),
                    role="action",
                    content=merged,
                    timestamp=ts or datetime.now(),
                    project_path=project_path,
                    git_branch=git_branch,
                )
            )

        meta = SessionMetadata(
            session_id=session_id,
            agent="omp",
            project_path=project_path,
            git_branch=git_branch,
            created_at=first_timestamp,
        )
        return new_turns, current_offset, meta
