"""Incremental parser for GitHub Copilot CLI session logs (~/.copilot/session-state/<uuid>/events.jsonl)."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import yaml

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


def _extract_error_text(data: Dict[str, Any]) -> str:
    err = data.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("text") or ""
        if msg:
            return str(msg)
        return json.dumps(err, ensure_ascii=False)
    if isinstance(err, str) and err.strip():
        return err

    res = data.get("result")
    if isinstance(res, dict):
        content = res.get("content") or res.get("output") or ""
        if content:
            return str(content)
    elif isinstance(res, str) and res.strip():
        return res
    return ""


class CopilotParser:
    def __init__(self, sanitizer: Optional[DeterministicSanitizer] = None):
        self.sanitizer = sanitizer or DeterministicSanitizer()

    def _load_workspace_meta(
        self, events_path: Path
    ) -> Tuple[str, str, str, str, Optional[datetime]]:
        """Read sibling workspace.yaml so incremental reads always retain session metadata."""
        default_sid = (
            events_path.parent.name
            if events_path.name == "events.jsonl"
            else events_path.stem
        )
        session_id = default_sid
        project_path = ""
        git_branch = ""
        title = ""
        created_at: Optional[datetime] = None

        ws_path = events_path.parent / "workspace.yaml"
        if not ws_path.is_file():
            return session_id, project_path, git_branch, title, created_at

        try:
            ws = yaml.safe_load(ws_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(ws, dict):
                if ws.get("id"):
                    session_id = str(ws["id"])
                cwd = ws.get("cwd") or ws.get("git_root")
                if cwd:
                    project_path = str(cwd)
                if ws.get("branch"):
                    git_branch = str(ws["branch"])
                if ws.get("name"):
                    title = str(ws["name"])
                created_at = _parse_iso_time(ws.get("created_at"))
        except Exception as e:
            logger.debug("Could not parse Copilot workspace.yaml %s: %s", ws_path, e)

        return session_id, project_path, git_branch, title, created_at

    def _flush_pending_actions(
        self,
        new_turns: List[NormalizedTurn],
        pending_actions: List[str],
        pending_idx_by_call_id: Dict[str, int],
        session_id: str,
        project_path: str,
        git_branch: str,
        ts: Optional[datetime],
    ) -> None:
        if not pending_actions:
            return
        merged = self.sanitizer.merge_actions(pending_actions)
        if merged:
            new_turns.append(
                NormalizedTurn(
                    agent="copilot",
                    session_id=session_id,
                    turn_index=len(new_turns),
                    role="action",
                    content=merged,
                    timestamp=ts or datetime.now(),
                    project_path=project_path,
                    git_branch=git_branch,
                )
            )
        pending_actions.clear()
        pending_idx_by_call_id.clear()

    def parse_file_incremental(
        self,
        file_path: Path | str,
        start_offset: int = 0,
    ) -> Tuple[List[NormalizedTurn], int, SessionMetadata]:
        """Read newly appended GitHub Copilot CLI JSONL events starting from start_offset."""
        path = Path(file_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Copilot events file not found: {path}")

        file_size = path.stat().st_size
        if start_offset > file_size:
            start_offset = 0

        session_id, project_path, git_branch, title, first_timestamp = (
            self._load_workspace_meta(path)
        )

        if start_offset >= file_size:
            meta = SessionMetadata(
                session_id=session_id,
                agent="copilot",
                project_path=project_path,
                git_branch=git_branch,
                created_at=first_timestamp,
                title=title,
            )
            return [], start_offset, meta

        new_turns: List[NormalizedTurn] = []
        current_offset = start_offset
        pending_actions: List[str] = []
        pending_idx_by_call_id: Dict[str, int] = {}
        ts: Optional[datetime] = None

        with open(path, "r", encoding="utf-8", errors="replace") as f:
            if start_offset > 0:
                f.seek(start_offset)

            while True:
                line_start_pos = f.tell()
                line = f.readline()
                if not line:
                    break

                # Roll back incomplete trailing line at EOF for clean retry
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

                if not isinstance(event, dict):
                    continue

                # Skip internal subagent events (e.g., autopilot-completion-review)
                if event.get("agentId"):
                    continue

                ev_ts = _parse_iso_time(event.get("timestamp"))
                if ev_ts:
                    ts = ev_ts
                    if first_timestamp is None:
                        first_timestamp = ev_ts

                ev_type = event.get("type")
                data = event.get("data")
                if not isinstance(data, dict):
                    data = {}

                if ev_type == "session.start":
                    if data.get("sessionId"):
                        session_id = str(data["sessionId"])
                    ctx = data.get("context")
                    if isinstance(ctx, dict):
                        cwd = ctx.get("cwd") or ctx.get("gitRoot")
                        if cwd and not project_path:
                            project_path = str(cwd)
                        branch = ctx.get("branch")
                        if branch and not git_branch:
                            git_branch = str(branch)
                    start_dt = _parse_iso_time(data.get("startTime"))
                    if start_dt and first_timestamp is None:
                        first_timestamp = start_dt

                elif ev_type == "user.message":
                    if data.get("source") in ("memory", "autopilot"):
                        continue
                    raw_content = data.get("content") or ""
                    sanitized_user = self.sanitizer.sanitize_user_message(
                        str(raw_content)
                    )
                    if sanitized_user:
                        self._flush_pending_actions(
                            new_turns,
                            pending_actions,
                            pending_idx_by_call_id,
                            session_id,
                            project_path,
                            git_branch,
                            ts,
                        )
                        new_turns.append(
                            NormalizedTurn(
                                agent="copilot",
                                session_id=session_id,
                                turn_index=len(new_turns),
                                role="user",
                                content=sanitized_user,
                                timestamp=ts or datetime.now(),
                                project_path=project_path,
                                git_branch=git_branch,
                            )
                        )

                elif ev_type == "human_response.recorded":
                    if data.get("actor") == "human_response":
                        resp = data.get("response")
                        if (
                            isinstance(resp, dict)
                            and resp.get("responseKind") == "ask_user"
                            and resp.get("content")
                        ):
                            self._flush_pending_actions(
                                new_turns,
                                pending_actions,
                                pending_idx_by_call_id,
                                session_id,
                                project_path,
                                git_branch,
                                ts,
                            )
                            q_msg = str(resp.get("message") or "").strip()
                            ans_raw = resp.get("content")
                            if isinstance(ans_raw, (dict, list)):
                                ans_str = json.dumps(ans_raw, ensure_ascii=False)
                            else:
                                ans_str = str(ans_raw)
                            formatted = (
                                f"[ask_user] {q_msg} -> {ans_str}".strip()
                                if q_msg
                                else f"[ask_user] {ans_str}".strip()
                            )
                            new_turns.append(
                                NormalizedTurn(
                                    agent="copilot",
                                    session_id=session_id,
                                    turn_index=len(new_turns),
                                    role="user",
                                    content=formatted,
                                    timestamp=ts or datetime.now(),
                                    project_path=project_path,
                                    git_branch=git_branch,
                                )
                            )

                elif ev_type == "tool.execution_start":
                    t_call_id = data.get("toolCallId")
                    t_name = str(data.get("toolName") or "Tool")
                    t_args = data.get("arguments") or {}
                    if isinstance(t_args, str):
                        try:
                            t_args = json.loads(t_args)
                        except Exception:
                            pass
                    act = self.sanitizer.sanitize_tool_action(t_name, t_args)
                    if t_call_id:
                        pending_idx_by_call_id[str(t_call_id)] = len(pending_actions)
                    pending_actions.append(act)

                elif ev_type == "tool.execution_complete":
                    if not data.get("success", True) and pending_actions:
                        t_call_id = data.get("toolCallId")
                        idx = (
                            pending_idx_by_call_id.get(str(t_call_id))
                            if t_call_id
                            else len(pending_actions) - 1
                        )
                        if idx is not None and 0 <= idx < len(pending_actions):
                            act = pending_actions[idx]
                            act_lower = act.lower()
                            if "[bash]" in act_lower or "[shell]" in act_lower:
                                raw_code = data.get("exitCode")
                                code = (
                                    raw_code
                                    if isinstance(raw_code, int) and raw_code != 0
                                    else 1
                                )
                                if act.endswith(" (exit 0)"):
                                    act = act[:-9] + f" (exit {code})"
                                else:
                                    act += f" (exit {code})"
                                err_text = _extract_error_text(data)
                                tail_n = self.sanitizer.config.failed_bash_tail_lines
                                lines = err_text.strip().splitlines()
                                if lines and tail_n > 0:
                                    err_tail = "\n  | ".join(lines[-tail_n:])
                                    act += f"\n  | Error Tail:\n  | {err_tail}"
                                pending_actions[idx] = act

                elif ev_type == "assistant.message":
                    asst_clean = str(data.get("content") or "").strip()
                    reasoning_raw = str(data.get("reasoningText") or "").strip()
                    thinking_clean = (
                        self.sanitizer.sanitize_thinking(reasoning_raw)
                        if reasoning_raw
                        else ""
                    )
                    tool_requests = data.get("toolRequests") or []

                    if asst_clean or (thinking_clean and not tool_requests):
                        self._flush_pending_actions(
                            new_turns,
                            pending_actions,
                            pending_idx_by_call_id,
                            session_id,
                            project_path,
                            git_branch,
                            ts,
                        )
                        combined = asst_clean
                        if thinking_clean:
                            if combined:
                                combined = (
                                    f"<thinking>\n{thinking_clean}\n</thinking>\n\n{combined}"
                                )
                            else:
                                combined = f"<thinking>\n{thinking_clean}\n</thinking>"
                        if combined:
                            new_turns.append(
                                NormalizedTurn(
                                    agent="copilot",
                                    session_id=session_id,
                                    turn_index=len(new_turns),
                                    role="assistant",
                                    content=combined,
                                    timestamp=ts or datetime.now(),
                                    project_path=project_path,
                                    git_branch=git_branch,
                                )
                            )

        self._flush_pending_actions(
            new_turns,
            pending_actions,
            pending_idx_by_call_id,
            session_id,
            project_path,
            git_branch,
            ts,
        )

        meta = SessionMetadata(
            session_id=session_id,
            agent="copilot",
            project_path=project_path,
            git_branch=git_branch,
            created_at=first_timestamp,
            title=title,
        )
        return new_turns, current_offset, meta
