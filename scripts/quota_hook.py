#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-crash lifecycle hook dispatcher for AGY-QuotaGuard.

Implements SessionStart, PreInvocation, PreToolUse, and Stop hooks using strict
Antigravity protojson output schemas (camelCase, fail-safe on unexpected errors).
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Dict, List

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import quota_core as core  # noqa: E402


READ_ONLY_TOOLS = {
    "read_file",
    "list_resources",
    "read_resource",
    "list_plugin_accounts",
    "manage_subagents",
    "manage_task",
    "update_focus",
    "update_steps",
    "view_file",
    "view_file_outline",
    "grep_search",
    "find_by_name",
}

ALLOWED_DRAIN_WRITE_HINTS = (
    "resume_summary",
    "handoff",
    "交接文档",
    "task_plan",
    "progress.md",
    "findings.md",
    "quota-guard",
    "quota_resume_summary",
)

ALLOWED_DRAIN_CMD_HINTS = (
    "quota_ctl.py",
    "quota_watchdog.py",
    "state_ctl.py",
    "git status",
    "git diff",
)


def _emit_json(obj: Dict[str, Any]) -> None:
    # ASCII-escaped JSON prevents Windows codepage corruption under cmd /c
    raw = json.dumps(obj, ensure_ascii=True).encode("utf-8")
    sys.stdout.buffer.write(raw + b"\n")
    sys.stdout.buffer.flush()


def _log_hook_error(data_dir: Path, text: str) -> None:
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        with open(data_dir / "hook_errors.log", "a", encoding="utf-8") as f:
            f.write(f"[{core.now_iso()}] {text}\n")
    except OSError:
        pass


def _unwrap_arg(val: Any) -> Any:
    if isinstance(val, dict) and len(val) == 1:
        for k in ("stringValue", "numberValue", "boolValue"):
            if k in val:
                return val[k]
    return val


def _extract_workspace(payload: Dict[str, Any]) -> str:
    ws_list = payload.get("workspacePaths")
    if isinstance(ws_list, list) and ws_list:
        return str(ws_list[0] or "")
    return str(payload.get("cwd") or "")


def _upsert_session(
    sessions_doc: Dict[str, Any],
    payload: Dict[str, Any],
    config: Dict[str, Any],
    data_dir: Path,
) -> Dict[str, Any]:
    cid = str(payload.get("conversationId") or "unknown")
    sessions: Dict[str, Any] = sessions_doc.setdefault("sessions", {})
    sess = sessions.get(cid)
    if not isinstance(sess, dict):
        sess = {
            "conversation_id": cid,
            "created_at": core.now_iso(),
            "state": "ACTIVE",
            "auto_resume": True,
            "is_subagent": None,
            "parent_conversation_id": "",
            "drain_invocations": 0,
            "drain_notice_cycle": "",
            "resumed_cycles": [],
            "active_context_tokens": 0,
        }
        sessions[cid] = sess

    ws = _extract_workspace(payload)
    if ws:
        sess["workspace"] = ws
    if payload.get("cwd"):
        sess["cwd"] = str(payload["cwd"])
    if payload.get("transcriptPath"):
        sess["transcript_path"] = str(payload["transcriptPath"])
    if payload.get("artifactDirectoryPath"):
        sess["artifact_dir"] = str(payload["artifactDirectoryPath"])
    if payload.get("modelName"):
        sess["model_name"] = str(payload["modelName"])
    sess["group"] = core.resolve_model_group(str(sess.get("model_name") or ""))
    sess["updated_at"] = core.now_iso()
    sess["updated_at_epoch"] = core.now_epoch()

    # Resolve root vs subagent once and cache
    if sess.get("is_subagent") is None and cid != "unknown":
        is_sub, parent_id = core.query_conversation_parent(cid, config=config)
        if is_sub is not None:
            sess["is_subagent"] = is_sub
            sess["parent_conversation_id"] = parent_id
            if is_sub:
                sess["auto_resume"] = bool(config.get("auto_resume_subagents", False))

    # Refresh token count from transcript tail
    t_path = str(sess.get("transcript_path") or "")
    if t_path:
        tok = core.read_transcript_active_tokens(t_path)
        if tok > 0:
            sess["active_context_tokens"] = tok

    sess["resume_summary_path"] = core.compute_resume_summary_path(sess, data_dir=data_dir)
    return sess


def _cycle_key(verdict: Dict[str, Any]) -> str:
    reset = str(verdict.get("active_reset_at") or "")
    phase = str(verdict.get("phase") or "")
    if reset:
        return f"{verdict.get('group', 'gemini')}:{reset}"
    return f"{verdict.get('group', 'gemini')}:{phase}"


def _is_path_allowed_during_drain(path_str: str, session: Dict[str, Any]) -> bool:
    if not path_str:
        return False
    low = path_str.replace("\\", "/").lower()
    if any(hint in low for hint in ALLOWED_DRAIN_WRITE_HINTS):
        return True
    art = str(session.get("artifact_dir") or "").replace("\\", "/").lower().rstrip("/")
    if art and low.startswith(art + "/"):
        return True
    return False


def _is_command_allowed_during_drain(cmd_str: str) -> bool:
    low = (cmd_str or "").lower()
    return any(hint in low for hint in ALLOWED_DRAIN_CMD_HINTS)


def handle_session_start(
    payload: Dict[str, Any],
    config: Dict[str, Any],
    lease: Dict[str, Any] | None,
    sessions_doc: Dict[str, Any],
    data_dir: Path,
) -> Dict[str, Any]:
    sess = _upsert_session(sessions_doc, payload, config, data_dir)
    verdict = core.evaluate_signal(lease, config, str(sess.get("model_name") or ""))
    if not verdict["armed"]:
        return {}
    if not verdict["signal_active"]:
        sess["state"] = "PAUSED_AWAITING_RESUME"
        sess["expected_resume_at"] = verdict.get("active_reset_at") or ""
        sess["paused_reason"] = verdict.get("reason") or verdict.get("phase")
    return {}


def handle_pre_invocation(
    payload: Dict[str, Any],
    config: Dict[str, Any],
    lease: Dict[str, Any] | None,
    sessions_doc: Dict[str, Any],
    data_dir: Path,
) -> Dict[str, Any]:
    sess = _upsert_session(sessions_doc, payload, config, data_dir)
    verdict = core.evaluate_signal(lease, config, str(sess.get("model_name") or ""))

    if not verdict["armed"] or verdict["signal_active"]:
        # Healthy green-light heartbeat: reset drain counters if resuming cleanly
        if sess.get("state") in ("DRAINING", "PAUSED_AWAITING_RESUME", "HARD_STOPPED"):
            sess["state"] = "ACTIVE"
            sess["drain_invocations"] = 0
            sess["drain_notice_cycle"] = ""
        return {}

    # Signal vanished (below threshold OR watchdog heartbeat expired)
    phase = str(verdict.get("phase") or "DRAIN")
    cycle = _cycle_key(verdict)
    is_sub = bool(sess.get("is_subagent"))
    max_drain = int(
        config.get("max_subagent_drain_invocations", 1)
        if is_sub
        else config.get("max_drain_invocations", 2)
    )
    if sess.get("drain_notice_cycle") != cycle:
        sess["drain_notice_cycle"] = cycle
        sess["drain_invocations"] = 0

    sess["expected_resume_at"] = verdict.get("active_reset_at") or ""
    sess["paused_reason"] = verdict.get("reason") or phase

    pct_5h = verdict.get("five_hour_pct")
    pct_wk = verdict.get("weekly_pct")
    pct_5h_str = f"{pct_5h:.2f}%" if isinstance(pct_5h, (int, float)) else "未知"
    pct_wk_str = f"{pct_wk:.2f}%" if isinstance(pct_wk, (int, float)) else "未知"
    reset_local = verdict.get("active_reset_local") or "未知"
    countdown = core.format_countdown(str(verdict.get("active_reset_at") or ""))
    summary_path = str(sess.get("resume_summary_path") or "")

    # Immediate hard stop when below safety floor OR summary turn budget is spent
    if phase == "HARD_STOP" or int(sess.get("drain_invocations", 0)) >= max_drain:
        sess["state"] = "PAUSED_AWAITING_RESUME"
        core.append_event(
            data_dir,
            {
                "event": "hard_terminate",
                "cid": sess["conversation_id"],
                "is_subagent": is_sub,
                "phase": phase,
                "reason": verdict.get("reason"),
                "five_hour_pct": pct_5h,
                "weekly_pct": pct_wk,
                "expected_resume_at": sess["expected_resume_at"],
            },
        )
        return {
            "injectSteps": [
                {
                    "errorMessage": {
                        "userMessage": (
                            f"[QuotaGuard 已暂停执行] 信号状态={phase}（5h 剩余 {pct_5h_str}，周剩余 {pct_wk_str}）。"
                            f"已停止后续模型调用并登记自动续跑，预计 {reset_local}（约 {countdown} 后）恢复时自动唤醒继续。"
                        )
                    }
                }
            ],
            "terminationBehavior": "terminate",
        }

    # First/allowed drain invocation: let agent use remaining buffer ONLY to write progress summary
    sess["state"] = "DRAINING"
    sess["drain_invocations"] = int(sess.get("drain_invocations", 0)) + 1
    first_notice = sess["drain_invocations"] == 1

    if first_notice:
        core.append_event(
            data_dir,
            {
                "event": "drain_triggered",
                "cid": sess["conversation_id"],
                "is_subagent": is_sub,
                "phase": phase,
                "reason": verdict.get("reason"),
                "five_hour_pct": pct_5h,
                "weekly_pct": pct_wk,
                "expected_resume_at": sess["expected_resume_at"],
            },
        )
        if is_sub:
            msg = (
                f"[QuotaGuard STOP SIGNAL - Subagent] 监控允许工作信号已消失（原因：{verdict.get('reason')}，"
                f"5h 剩余 {pct_5h_str}，周剩余 {pct_wk_str}，预计重置 {reset_local}）。\n"
                "立即停止一切新代码编辑、命令执行与子任务派遣。请用不超过 8 行简明总结当前子任务已完成内容、"
                "改动文件路径与剩余未完项，通过 send_message 发回父节点（或直接输出），然后立刻结束本轮（不再调用工具）。"
            )
        else:
            compact_hint = ""
            tok = int(sess.get("active_context_tokens", 0) or 0)
            thr = int(config.get("compact_token_threshold", 150000))
            if tok >= thr:
                compact_hint = f"当前上下文约 {tok:,} tokens（已超 {thr:,}），恢复时看门狗将自动附加 /compact 压缩上下文再续跑。"
            msg = (
                f"[QuotaGuard STOP SIGNAL] 监控允许工作信号已消失（状态：{phase}，原因：{verdict.get('reason')}，"
                f"5h 剩余 {pct_5h_str}，周剩余 {pct_wk_str}，预计重置时间：{reset_local}，约 {countdown} 后）。\n"
                "强制指令：\n"
                "1. 立即停止推进新功能、代码修改、长命令与新子智能体调用（PreToolUse 已锁定高耗工具）。\n"
                f"2. 立即用剩余额度将当前任务进度、已完成清单、关键文件路径、在跑子任务 ID 及精确下一步写入 `{summary_path}`（可顺带更新交接文档）。\n"
                f"3. 向用户简短汇报暂停原因、当前进度和预计自动恢复时间，然后停止调用工具结束本轮。{compact_hint}\n"
                "4. 额度恢复后看门狗将自动唤醒本会话继续工作，无需用户手动输入“继续”。"
            )
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": msg,
                    }
                }
            ]
        }

    # Second (final) drain invocation: remind to finish reply without calling more tools
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": (
                        "[QuotaGuard FINAL SUMMARY TURN] 这是软着陆最后一次模型调用。请不再调用任何工具，"
                        "直接向用户输出精炼进度总结并结束本轮，等待看门狗在额度恢复后自动续跑。"
                    )
                }
            }
        ]
    }


def handle_pre_tool_use(
    payload: Dict[str, Any],
    config: Dict[str, Any],
    lease: Dict[str, Any] | None,
    sessions_doc: Dict[str, Any],
    data_dir: Path,
) -> Dict[str, Any]:
    sess = _upsert_session(sessions_doc, payload, config, data_dir)
    verdict = core.evaluate_signal(lease, config, str(sess.get("model_name") or ""))

    if not verdict["armed"] or verdict["signal_active"]:
        return {"decision": "allow"}

    tc = payload.get("toolCall") or {}
    tname = str(tc.get("name") or "")
    raw_args = tc.get("args") or {}
    args = {k: _unwrap_arg(v) for k, v in raw_args.items()} if isinstance(raw_args, dict) else {}

    # Always allow QuotaGuard/StateGuard inspection commands so user is never locked out
    if tname == "run_command":
        cmd = str(args.get("CommandLine") or "")
        if _is_command_allowed_during_drain(cmd):
            return {"decision": "allow"}
        return {
            "decision": "deny",
            "reason": (
                f"[QuotaGuard] 额度信号已暂停（{verdict.get('phase')} / {verdict.get('reason')}），"
                "软着陆期禁止执行业务命令；请直接写入进度总结并结束本轮。"
            ),
        }

    # In HARD_STOP, deny all non-read tools immediately
    if verdict.get("phase") == "HARD_STOP":
        if tname in READ_ONLY_TOOLS:
            return {"decision": "allow"}
        return {
            "decision": "deny",
            "reason": "[QuotaGuard] 已触发硬停安全底线，禁止继续调用写入或执行工具。",
        }

    # In DRAIN / LEASE_EXPIRED / LEASE_MISSING: allow read-only, summary writes, and subagent status report
    if tname in READ_ONLY_TOOLS:
        return {"decision": "allow"}

    if tname == "send_message" and bool(sess.get("is_subagent")):
        return {"decision": "allow"}

    if tname in ("write_file", "edit_file"):
        path_arg = str(args.get("Path") or "")
        if _is_path_allowed_during_drain(path_arg, sess):
            return {"decision": "allow"}
        return {
            "decision": "deny",
            "reason": (
                f"[QuotaGuard] 软着陆期禁止修改业务文件（{path_arg}）；"
                f"仅允许写入总结与交接文档（如 {sess.get('resume_summary_path')}）。"
            ),
        }

    return {
        "decision": "deny",
        "reason": (
            f"[QuotaGuard] 额度信号已暂停（{verdict.get('phase')}），软着陆期已禁用 `{tname}`；"
            "请直接完成进度总结并结束本轮。"
        ),
    }


def handle_stop(
    payload: Dict[str, Any],
    config: Dict[str, Any],
    lease: Dict[str, Any] | None,
    sessions_doc: Dict[str, Any],
    data_dir: Path,
) -> Dict[str, Any]:
    sess = _upsert_session(sessions_doc, payload, config, data_dir)
    term_reason = str(payload.get("terminationReason") or "NO_TOOL_CALL")
    err_text = str(payload.get("error") or "").strip()
    sess["last_termination_reason"] = term_reason
    if err_text:
        sess["last_error"] = err_text[:400]

    verdict = core.evaluate_signal(lease, config, str(sess.get("model_name") or ""))

    # Mark awaiting auto-resume if stopped while signal inactive OR stopped by an unexpected quota error
    hit_quota_err = (term_reason == "ERROR" and core.is_quota_error_text(err_text))
    if (verdict["armed"] and not verdict["signal_active"]) or hit_quota_err:
        sess["state"] = "PAUSED_AWAITING_RESUME"
        if not sess.get("expected_resume_at"):
            sess["expected_resume_at"] = verdict.get("active_reset_at") or ""
        if hit_quota_err:
            sess["paused_reason"] = "unexpected_quota_error"
            sess["force_probe_requested"] = True
        core.append_event(
            data_dir,
            {
                "event": "paused_awaiting_resume",
                "cid": sess["conversation_id"],
                "is_subagent": bool(sess.get("is_subagent")),
                "term_reason": term_reason,
                "expected_resume_at": sess.get("expected_resume_at", ""),
                "active_context_tokens": sess.get("active_context_tokens", 0),
                "summary_path": sess.get("resume_summary_path", ""),
            },
        )
    else:
        if sess.get("state") == "DRAINING":
            sess["state"] = "ACTIVE"
        sess["drain_invocations"] = 0

    return {"decision": "stop"}


def main() -> int:
    data_dir = core.get_data_dir()
    raw_stdin = b""
    try:
        raw_stdin = sys.stdin.buffer.read()
        if not raw_stdin.strip():
            _emit_json({})
            return 0
        payload = json.loads(raw_stdin.decode("utf-8", errors="replace"))
        if not isinstance(payload, dict):
            _emit_json({})
            return 0

        event = str(payload.get("hookEventName") or "")
        with core.state_lock(data_dir):
            config = core.load_config(data_dir)
            lease = core.load_lease(data_dir)
            sessions_doc = core.load_sessions(data_dir)

            if event == "SessionStart":
                out = handle_session_start(payload, config, lease, sessions_doc, data_dir)
            elif event == "PreInvocation":
                out = handle_pre_invocation(payload, config, lease, sessions_doc, data_dir)
            elif event == "PreToolUse":
                out = handle_pre_tool_use(payload, config, lease, sessions_doc, data_dir)
            elif event == "Stop":
                out = handle_stop(payload, config, lease, sessions_doc, data_dir)
            else:
                out = {}

            core.save_sessions(sessions_doc, data_dir)

        _emit_json(out)
        return 0
    except Exception:
        _log_hook_error(data_dir, traceback.format_exc())
        if b'"Stop"' in raw_stdin:
            _emit_json({"decision": "stop"})
        elif b'"PreToolUse"' in raw_stdin:
            _emit_json({"decision": "allow"})
        else:
            _emit_json({})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
