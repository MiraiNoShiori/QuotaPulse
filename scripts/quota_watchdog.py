#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Quota Watchdog & Deterministic Auto-Resume Gate for AGY-QuotaGuard.

Responsibilities:
1. Polls real 5h/weekly quotas via `agy usage --json` (0 token consumption).
2. Issues TTL-bounded heartbeat leases in `~/.gemini/quota-guard/lease.json`.
3. Intelligently backs off polling while paused until approaching `reset_time`.
4. Automatically wakes `PAUSED_AWAITING_RESUME` root conversations once quota
   recovers, checking `ConversationService/GetConversation` for IDLE state and
   prepending `/compact` whenever active context >= 150,000 tokens.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import quota_core as core  # noqa: E402


def _log(data_dir: Path, msg: str, verbose: bool = False) -> None:
    line = f"[{core.now_iso()}] {msg}"
    if verbose:
        print(line, flush=True)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        with open(data_dir / "watchdog.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def get_conversation_run_state(cid: str, timeout: float = 4.0) -> Optional[str]:
    """Queries Antigravity ConversationService/GetConversation for live runState."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr:
        return None
    body = json.dumps({"conversationId": cid}).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
    }
    if csrf:
        headers["x-antigravity-csrf-token"] = csrf
    req = urllib.request.Request(
        f"http://{addr}/product.v1.ConversationService/GetConversation",
        data=body,
        headers=headers,
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        state = (data.get("state") or {}).get("runState")
        return str(state) if state else None
    except Exception:
        return None


def build_resume_prompt(
    session: Dict[str, Any],
    group_entry: Dict[str, Any],
    config: Dict[str, Any],
) -> Tuple[str, bool, int]:
    """Builds the auto-resume message, automatically prepending /compact when tokens >= threshold."""
    t_path = str(session.get("transcript_path") or "")
    fresh_tok = core.read_transcript_active_tokens(t_path) if t_path else 0
    tokens = max(fresh_tok, int(session.get("active_context_tokens", 0) or 0))
    threshold = int(config.get("compact_token_threshold", 150000))
    use_compact = tokens >= threshold

    pct_5h = float(group_entry.get("five_hour_pct", 0.0))
    pct_wk = float(group_entry.get("weekly_pct", 0.0))
    summary_path = str(session.get("resume_summary_path") or "")

    core_instruction = (
        f"[QuotaGuard AUTO-RESUME] 额度已恢复（5h 剩余 {pct_5h:.1f}%，周剩余 {pct_wk:.1f}%）。"
        f"请先读取 `{summary_path}`（如存在）并检查 `manage_subagents(Action=\"list\")` 核对当前断点，"
        "然后无缝继续完成之前未完成的任务。"
    )
    if use_compact:
        prompt = (
            f"/compact 保留当前任务目标、已完成改动、关键文件路径、活跃子智能体 ID 和剩余待办清单，"
            f"压缩历史上下文后立即执行：{core_instruction}"
        )
    else:
        prompt = core_instruction
    return prompt, use_compact, tokens


def dispatch_agentapi_resume(
    cid: str,
    prompt: str,
    config: Dict[str, Any],
    dry_run: bool = False,
) -> Tuple[bool, str]:
    bin_path = core.resolve_agentapi_bin(config)
    if not bin_path:
        return False, "agentapi binary not found"
    cmd = [bin_path, "send-message", "--as-user", cid, prompt]
    if dry_run:
        return True, f"DRY_RUN: {' '.join(cmd[:4])} <prompt:{len(prompt)} chars>"
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
        if proc.returncode == 0:
            return True, (proc.stdout or "OK").strip()[:300]
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return False, err[:400]
    except Exception as exc:
        return False, str(exc)


def _should_skip_probe_for_backoff(
    prev_lease: Optional[Dict[str, Any]],
    sessions_doc: Dict[str, Any],
    config: Dict[str, Any],
    now_ts: float,
    force_probe: bool,
) -> Tuple[bool, str]:
    if force_probe or not isinstance(prev_lease, dict):
        return False, "no_prev_lease_or_forced"

    # Never skip if any session explicitly flagged an unexpected quota error
    for sess in (sessions_doc.get("sessions") or {}).values():
        if isinstance(sess, dict) and sess.get("force_probe_requested"):
            return False, "session_force_probe_requested"

    groups = prev_lease.get("groups") or {}
    if not groups:
        return False, "empty_groups"

    lead = float(config.get("paused_backoff_lead_sec", 120))
    grace = float(config.get("resume_grace_sec", 15))

    # Only back off if at least one group is paused AND all paused groups are still far from reset
    # AND no non-paused group currently has an active running session needing live monitoring.
    paused_groups = [g for g in groups.values() if isinstance(g, dict) and not g.get("signal_active", True)]
    if not paused_groups:
        return False, "no_paused_groups"

    active_session_groups = {
        str(s.get("group") or "gemini")
        for s in (sessions_doc.get("sessions") or {}).values()
        if isinstance(s, dict) and s.get("state") in ("ACTIVE", "DRAINING")
    }
    for gname in active_session_groups:
        g = groups.get(gname)
        if isinstance(g, dict) and g.get("signal_active", True):
            return False, f"active_session_in_running_group:{gname}"

    soonest_reset = min(
        (float(g.get("active_reset_epoch") or 0.0) for g in paused_groups if float(g.get("active_reset_epoch") or 0.0) > 0),
        default=0.0,
    )
    if soonest_reset <= 0:
        return False, "unknown_reset_epoch"

    if now_ts < (soonest_reset - lead):
        return True, f"paused_backoff_until_{core.format_local_time(core.now_utc_iso(soonest_reset - lead))}"
    if now_ts < (soonest_reset + grace) and now_ts >= soonest_reset:
        # Right at reset boundary: probe immediately
        return False, "at_reset_boundary"
    return False, "approaching_or_past_reset"


def run_tick(
    data_dir: Optional[Path] = None,
    force_probe: bool = False,
    dry_run_resume: bool = False,
    verbose: bool = False,
    now_ts: Optional[float] = None,
    usage_fetcher: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    run_state_checker: Optional[Callable[[str], Optional[str]]] = None,
    resume_dispatcher: Optional[Callable[[str, str, Dict[str, Any], bool], Tuple[bool, str]]] = None,
) -> Dict[str, Any]:
    """Executes one deterministic watchdog tick: probe -> renew lease -> auto-resume recovered sessions."""
    root = data_dir or core.get_data_dir()
    ts = now_ts if now_ts is not None else core.now_epoch()
    fetcher = usage_fetcher or (lambda cfg: core.query_agy_usage(cfg))
    state_checker = run_state_checker or get_conversation_run_state
    dispatcher = resume_dispatcher or dispatch_agentapi_resume

    with core.state_lock(root):
        config = core.load_config(root)
        prev_lease = core.load_lease(root)
        sessions_doc = core.load_sessions(root)

        ttl = float(config.get("lease_ttl_sec", 360))
        skip_probe, backoff_reason = _should_skip_probe_for_backoff(
            prev_lease, sessions_doc, config, ts, force_probe
        )

        probed = False
        probe_error = ""
        if skip_probe and isinstance(prev_lease, dict):
            lease = dict(prev_lease)
            lease["issued_at"] = core.now_iso(ts)
            lease["issued_at_epoch"] = ts
            lease["expires_at"] = core.now_iso(ts + ttl)
            lease["expires_at_epoch"] = ts + ttl
            lease["last_tick_mode"] = "backoff_renew"
            lease["backoff_reason"] = backoff_reason
            core.save_lease(lease, root)
            _log(root, f"tick backoff_renew ({backoff_reason})", verbose=verbose)
        else:
            try:
                usage_data = fetcher(config)
                probed = True
                buckets = usage_data.get("buckets") or {}
                prev_groups = (prev_lease or {}).get("groups") or {}
                new_groups: Dict[str, Any] = {}
                for gkey, gcfg in (config.get("groups") or {}).items():
                    if not isinstance(gcfg, dict):
                        continue
                    new_groups[gkey] = core.compute_group_lease_entry(
                        gkey,
                        gcfg,
                        buckets,
                        prev_groups.get(gkey) if isinstance(prev_groups, dict) else None,
                        ts,
                    )

                lease = {
                    "version": 1,
                    "source": "agy_usage_json",
                    "issued_at": core.now_iso(ts),
                    "issued_at_epoch": ts,
                    "expires_at": core.now_iso(ts + ttl),
                    "expires_at_epoch": ts + ttl,
                    "poll_interval_sec": int(config.get("poll_interval_sec", 120)),
                    "lease_ttl_sec": int(ttl),
                    "last_tick_mode": "live_probe",
                    "groups": new_groups,
                }
                core.save_lease(lease, root)

                # Clear force_probe flags after a successful fresh probe
                for sess in (sessions_doc.get("sessions") or {}).values():
                    if isinstance(sess, dict) and sess.get("force_probe_requested"):
                        sess["force_probe_requested"] = False

                g_gem = new_groups.get("gemini") or {}
                _log(
                    root,
                    f"tick live_probe ok: gemini 5h={g_gem.get('five_hour_pct')}% "
                    f"(reset {g_gem.get('five_hour_reset_local')}), "
                    f"weekly={g_gem.get('weekly_pct')}%, state={g_gem.get('state')}",
                    verbose=verbose,
                )
            except Exception as exc:
                probe_error = str(exc)
                lease = prev_lease
                _log(root, f"tick probe FAILED: {probe_error}", verbose=verbose)
                core.append_event(root, {"event": "probe_error", "error": probe_error[:300]})

        # Attempt auto-resume for any paused root conversations whose group is now RUNNING
        resumed_results: List[Dict[str, Any]] = []
        if (
            config.get("auto_resume_enabled", True)
            and isinstance(lease, dict)
            and float(lease.get("expires_at_epoch") or 0.0) >= ts
        ):
            groups = lease.get("groups") or {}
            sessions = sessions_doc.get("sessions") or {}
            for cid, sess in sessions.items():
                if not isinstance(sess, dict):
                    continue
                if sess.get("state") != "PAUSED_AWAITING_RESUME":
                    continue
                if not sess.get("auto_resume", True):
                    continue
                if sess.get("is_subagent") and not config.get("auto_resume_subagents", False):
                    continue

                gkey = str(sess.get("group") or "gemini")
                g_entry = groups.get(gkey)
                if not isinstance(g_entry, dict) or not g_entry.get("signal_active", False):
                    continue

                cycle_id = str(sess.get("expected_resume_at") or sess.get("drain_notice_cycle") or "manual")
                resumed_cycles: List[str] = list(sess.get("resumed_cycles") or [])
                if cycle_id in resumed_cycles:
                    continue

                run_state = state_checker(cid)
                if run_state in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"):
                    resumed_results.append(
                        {"cid": cid, "status": "skipped_busy", "run_state": run_state}
                    )
                    continue

                prompt, used_compact, tokens = build_resume_prompt(sess, g_entry, config)
                ok, detail = dispatcher(cid, prompt, config, dry_run_resume)
                entry_res = {
                    "cid": cid,
                    "status": "dry_run" if (ok and dry_run_resume) else ("resumed" if ok else "failed"),
                    "used_compact": used_compact,
                    "active_context_tokens": tokens,
                    "run_state": run_state or "UNKNOWN",
                    "detail": detail,
                }
                resumed_results.append(entry_res)

                if ok and not dry_run_resume:
                    sess["state"] = "RESUMED"
                    sess["last_resumed_at"] = core.now_iso(ts)
                    sess["last_resume_used_compact"] = used_compact
                    sess["drain_invocations"] = 0
                    sess["drain_notice_cycle"] = ""
                    sess["expected_resume_at"] = ""
                    resumed_cycles.append(cycle_id)
                    sess["resumed_cycles"] = resumed_cycles[-20:]
                    core.append_event(
                        root,
                        {
                            "event": "auto_resumed",
                            "cid": cid,
                            "group": gkey,
                            "used_compact": used_compact,
                            "active_context_tokens": tokens,
                            "five_hour_pct": g_entry.get("five_hour_pct"),
                            "weekly_pct": g_entry.get("weekly_pct"),
                        },
                    )
                    _log(
                        root,
                        f"AUTO-RESUMED {cid} (compact={used_compact}, tokens={tokens}): {detail}",
                        verbose=verbose,
                    )
                elif not ok:
                    core.append_event(
                        root,
                        {"event": "auto_resume_failed", "cid": cid, "error": detail[:300]},
                    )
                    _log(root, f"AUTO-RESUME FAILED for {cid}: {detail}", verbose=verbose)

        core.save_sessions(sessions_doc, root)

    return {
        "ok": not bool(probe_error),
        "probed": probed,
        "skipped_backoff": skip_probe,
        "backoff_reason": backoff_reason if skip_probe else "",
        "probe_error": probe_error,
        "lease": lease,
        "resumed": resumed_results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="AGY-QuotaGuard Watchdog & Auto-Resume Daemon")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Run one tick immediately and exit")
    mode.add_argument("--sidecar-tick", action="store_true", help="Scheduled automation single tick (quiet, exit 0 on recoverable backoff)")
    mode.add_argument("--daemon", action="store_true", help="Run continuously in a loop")
    parser.add_argument("--force-probe", action="store_true", help="Ignore paused backoff and probe agy usage immediately")
    parser.add_argument("--dry-run-resume", action="store_true", help="Preview auto-resume without calling agentapi")
    parser.add_argument("--interval", type=int, default=0, help="Override daemon sleep interval in seconds")
    parser.add_argument("--json", action="store_true", help="Print JSON summary")
    parser.add_argument("--verbose", action="store_true", help="Print progress logs to stdout")
    args = parser.parse_args()

    data_dir = core.get_data_dir()

    if args.daemon:
        cfg = core.load_config(data_dir)
        sleep_sec = max(30, int(args.interval or cfg.get("poll_interval_sec", 120)))
        _log(data_dir, f"daemon started (interval={sleep_sec}s)", verbose=True)
        try:
            while True:
                run_tick(
                    data_dir=data_dir,
                    force_probe=False,
                    dry_run_resume=args.dry_run_resume,
                    verbose=args.verbose,
                )
                time.sleep(sleep_sec)
        except KeyboardInterrupt:
            _log(data_dir, "daemon stopped by user", verbose=True)
            return 0

    result = run_tick(
        data_dir=data_dir,
        force_probe=args.force_probe or args.once,
        dry_run_resume=args.dry_run_resume,
        verbose=args.verbose,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif not args.sidecar_tick:
        lease = result.get("lease") or {}
        g = (lease.get("groups") or {}).get("gemini") or {}
        print(
            f"[QuotaGuard] ok={result['ok']} mode={lease.get('last_tick_mode', 'none')} "
            f"gemini_5h={g.get('five_hour_pct')}% (reset {g.get('five_hour_reset_local')}) "
            f"gemini_weekly={g.get('weekly_pct')}% state={g.get('state')} "
            f"resumed={len(result.get('resumed') or [])}"
        )
    return 0 if (result["ok"] or args.sidecar_tick) else 1


if __name__ == "__main__":
    raise SystemExit(main())
