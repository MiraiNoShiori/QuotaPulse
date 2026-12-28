#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Management CLI for AGY-QuotaGuard (status, probe, arm/disarm, config, simulate, doctor)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import quota_core as core  # noqa: E402
import quota_watchdog as watchdog  # noqa: E402


def cmd_status(args: argparse.Namespace) -> int:
    data_dir = core.get_data_dir()
    cfg = core.load_config(data_dir)
    lease = core.load_lease(data_dir)
    sessions_doc = core.load_sessions(data_dir)

    verdict_gem = core.evaluate_signal(lease, cfg, "gemini")
    verdict_3p = core.evaluate_signal(lease, cfg, "claude")

    paused_queue = []
    for cid, s in (sessions_doc.get("sessions") or {}).items():
        if isinstance(s, dict) and s.get("state") in ("DRAINING", "PAUSED_AWAITING_RESUME"):
            paused_queue.append(
                {
                    "conversation_id": cid,
                    "state": s.get("state"),
                    "group": s.get("group"),
                    "is_subagent": bool(s.get("is_subagent")),
                    "auto_resume": bool(s.get("auto_resume", True)),
                    "active_context_tokens": int(s.get("active_context_tokens", 0) or 0),
                    "will_compact": int(s.get("active_context_tokens", 0) or 0)
                    >= int(cfg.get("compact_token_threshold", 150000)),
                    "expected_resume_at": s.get("expected_resume_at", ""),
                    "expected_resume_local": core.format_local_time(str(s.get("expected_resume_at") or "")),
                    "summary_path": s.get("resume_summary_path", ""),
                }
            )

    summary = {
        "data_dir": str(data_dir),
        "armed": bool(cfg.get("armed", False)),
        "agy_bin": core.resolve_agy_bin(cfg),
        "agentapi_bin": core.resolve_agentapi_bin(cfg),
        "compact_token_threshold": int(cfg.get("compact_token_threshold", 150000)),
        "thresholds_gemini": cfg["groups"]["gemini"],
        "gemini": verdict_gem,
        "3p": verdict_3p,
        "paused_or_draining_sessions": paused_queue,
        "total_tracked_sessions": len(sessions_doc.get("sessions") or {}),
    }

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    print("=== QuotaPulse (quota-guard) 状态 ===")
    print(f"看门狗武装状态 : {'ARMED (已武装)' if summary['armed'] else 'DISARMED (已解除)'}")
    print(f"agy CLI 路径   : {summary['agy_bin'] or '未找到'}")
    print(f"agentapi 路径  : {summary['agentapi_bin'] or '未找到'}")
    print(f"自动 /compact  : 上下文 >= {summary['compact_token_threshold']:,} tokens")
    t = summary["thresholds_gemini"]
    print(
        f"Gemini 阈值    : 5h 软停 <= {t['stop_5h_pct']}% | 硬停 <= {t['hard_stop_5h_pct']}% | 恢复 >= {t['resume_5h_pct']}% "
        f"| 周软停 <= {t['stop_weekly_pct']}%"
    )
    print(
        f"Gemini 实时信号: phase={verdict_gem['phase']} signal_active={verdict_gem['signal_active']} "
        f"5h={verdict_gem.get('five_hour_pct')}% (重置: {verdict_gem.get('five_hour_reset_local', 'N/A')}) "
        f"周={verdict_gem.get('weekly_pct')}% (重置: {verdict_gem.get('weekly_reset_local', 'N/A')}) "
        f"租约剩余TTL={verdict_gem.get('lease_remaining_ttl_sec')}s"
    )
    print(
        f"3P 实时信号    : phase={verdict_3p['phase']} signal_active={verdict_3p['signal_active']} "
        f"5h={verdict_3p.get('five_hour_pct')}% 周={verdict_3p.get('weekly_pct')}%"
    )
    if paused_queue:
        print(f"待自动续跑队列 ({len(paused_queue)}):")
        for item in paused_queue:
            print(
                f"  - {item['conversation_id'][:8]} [{item['state']}] group={item['group']} "
                f"tokens={item['active_context_tokens']:,} compact={item['will_compact']} "
                f"resume_at={item['expected_resume_local']}"
            )
    else:
        print("待自动续跑队列 : 空")
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    res = watchdog.run_tick(
        force_probe=True,
        dry_run_resume=args.dry_run_resume,
        verbose=args.verbose,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        return cmd_status(argparse.Namespace(json=False))
    return 0 if res["ok"] else 1


def cmd_arm(args: argparse.Namespace) -> int:
    data_dir = core.get_data_dir()
    with core.state_lock(data_dir):
        cfg = core.load_config(data_dir)
        cfg["armed"] = True
        core.save_config(cfg, data_dir)
    if not args.no_probe:
        res = watchdog.run_tick(data_dir=data_dir, force_probe=True, dry_run_resume=True)
        if not res["ok"]:
            print(f"[QuotaGuard] 已武装，但首次探针失败: {res['probe_error']}", file=sys.stderr)
            return 1
    print("[QuotaGuard] 已武装 (armed=true) 并签发新鲜心跳租约。")
    return 0


def cmd_disarm(args: argparse.Namespace) -> int:
    data_dir = core.get_data_dir()
    with core.state_lock(data_dir):
        cfg = core.load_config(data_dir)
        cfg["armed"] = False
        core.save_config(cfg, data_dir)
    print("[QuotaGuard] 已解除武装 (armed=false)，钩子将静默放行所有会话。")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    data_dir = core.get_data_dir()
    with core.state_lock(data_dir):
        cfg = core.load_config(data_dir)
        group = args.group or "gemini"
        gcfg = cfg["groups"].setdefault(group, dict(core.DEFAULT_CONFIG["groups"]["gemini"]))

        if args.stop_5h is not None:
            gcfg["stop_5h_pct"] = float(args.stop_5h)
        if args.hard_stop_5h is not None:
            gcfg["hard_stop_5h_pct"] = float(args.hard_stop_5h)
        if args.resume_5h is not None:
            gcfg["resume_5h_pct"] = float(args.resume_5h)
        if args.stop_weekly is not None:
            gcfg["stop_weekly_pct"] = float(args.stop_weekly)
        if args.hard_stop_weekly is not None:
            gcfg["hard_stop_weekly_pct"] = float(args.hard_stop_weekly)
        if args.resume_weekly is not None:
            gcfg["resume_weekly_pct"] = float(args.resume_weekly)
        if args.poll_interval is not None:
            cfg["poll_interval_sec"] = max(30, int(args.poll_interval))
        if args.lease_ttl is not None:
            cfg["lease_ttl_sec"] = max(60, int(args.lease_ttl))
        if args.compact_tokens is not None:
            cfg["compact_token_threshold"] = max(10000, int(args.compact_tokens))
        if args.agy_bin is not None:
            cfg["agy_bin"] = args.agy_bin.strip()

        core.save_config(cfg, data_dir)
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


def cmd_watch_session(args: argparse.Namespace) -> int:
    data_dir = core.get_data_dir()
    with core.state_lock(data_dir):
        sdoc = core.load_sessions(data_dir)
        sess = sdoc["sessions"].setdefault(
            args.conversation_id,
            {
                "conversation_id": args.conversation_id,
                "created_at": core.now_iso(),
                "state": "ACTIVE",
                "group": "gemini",
                "is_subagent": False,
                "parent_conversation_id": "",
                "drain_invocations": 0,
                "drain_notice_cycle": "",
                "resumed_cycles": [],
                "active_context_tokens": 0,
            },
        )
        sess["auto_resume"] = not args.disable
        sess["updated_at"] = core.now_iso()
        core.save_sessions(sdoc, data_dir)
    print(f"[QuotaGuard] 会话 {args.conversation_id} auto_resume={not args.disable}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Runs end-to-end diagnostics including hook protojson checks in an isolated temp dir."""
    data_dir = core.get_data_dir()
    cfg = core.load_config(data_dir)
    agy_bin = core.resolve_agy_bin(cfg)
    agentapi_bin = core.resolve_agentapi_bin(cfg)

    checks = []

    # 1. Check agy & agentapi binaries (required in live mode; informational in --offline / CI mode)
    checks.append(("agy_bin_found", True if args.offline else bool(agy_bin), agy_bin or "not installed (skipped in --offline)"))
    checks.append(("agentapi_bin_found", True if args.offline else bool(agentapi_bin), agentapi_bin or "not installed (skipped in --offline)"))

    if agy_bin and not args.offline:
        try:
            u = core.query_agy_usage(cfg)
            b5 = (u.get("buckets") or {}).get("gemini-5h") or {}
            bw = (u.get("buckets") or {}).get("gemini-weekly") or {}
            checks.append(
                (
                    "agy_usage_live_probe",
                    bool(b5 and bw),
                    f"5h={b5.get('remaining_pct')}% reset={b5.get('reset_time')} | weekly={bw.get('remaining_pct')}%",
                )
            )
        except Exception as exc:
            checks.append(("agy_usage_live_probe", False, str(exc)))

    # 2. Check hooks.json schema & isolated hook execution
    plugin_root = SCRIPT_DIR.parent
    hooks_json = plugin_root / "hooks.json"
    try:
        hdata = json.loads(hooks_json.read_text(encoding="utf-8"))
        lc = hdata.get("quota-guard-lifecycle") or {}
        ok_hooks = all(k in lc for k in ("SessionStart", "PreInvocation", "PreToolUse", "Stop"))
        checks.append(("hooks_json_valid", ok_hooks, str(hooks_json)))
    except Exception as exc:
        checks.append(("hooks_json_valid", False, str(exc)))

    hook_script = SCRIPT_DIR / "quota_hook.py"
    with tempfile.TemporaryDirectory(prefix="qg_doctor_") as tmp:
        env = dict(**__import__("os").environ)
        env["QUOTA_GUARD_HOME"] = tmp
        tmp_dir = Path(tmp)
        armed_cfg = dict(core.DEFAULT_CONFIG)
        armed_cfg["armed"] = True
        core.save_config(armed_cfg, tmp_dir)

        # Simulate active low-quota lease (8% 5h => DRAIN)
        now_ts = core.now_epoch()
        lease = {
            "version": 1,
            "issued_at": core.now_iso(now_ts),
            "issued_at_epoch": now_ts,
            "expires_at": core.now_iso(now_ts + 300),
            "expires_at_epoch": now_ts + 300,
            "groups": {
                "gemini": {
                    "state": "PAUSED",
                    "signal_active": False,
                    "reason": "5h_below_stop",
                    "five_hour_pct": 8.0,
                    "weekly_pct": 50.0,
                    "active_reset_at": core.now_utc_iso(now_ts + 7200),
                    "active_reset_epoch": now_ts + 7200,
                }
            },
        }
        core.save_lease(lease, tmp_dir)

        def _invoke_hook(payload: Dict[str, Any]) -> Dict[str, Any]:
            p = subprocess.run(
                [sys.executable, "-X", "utf8", str(hook_script)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=8,
            )
            if p.returncode != 0:
                raise RuntimeError(f"hook exit {p.returncode}: {p.stderr}")
            return json.loads(p.stdout)

        try:
            r_pre = _invoke_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "doctor-root-0001",
                    "modelName": "Gemini Neon (XHigh)",
                    "workspacePaths": [tmp],
                    "invocationNum": 0,
                }
            )
            ok_drain = bool(r_pre.get("injectSteps")) and "QuotaGuard STOP SIGNAL" in json.dumps(r_pre)
            checks.append(("hook_drain_injection", ok_drain, "PreInvocation injected stop-and-summarize"))

            r_deny = _invoke_hook(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "doctor-root-0001",
                    "modelName": "Gemini Neon (XHigh)",
                    "toolCall": {"id": "t1", "name": "invoke_subagent", "args": {}},
                }
            )
            checks.append(("hook_tool_gate_deny", r_deny.get("decision") == "deny", str(r_deny.get("decision"))))

            r_allow = _invoke_hook(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "doctor-root-0001",
                    "modelName": "Gemini Neon (XHigh)",
                    "toolCall": {
                        "id": "t2",
                        "name": "write_file",
                        "args": {"Path": str(tmp_dir / "QUOTA_RESUME_SUMMARY_doctor-r.md")},
                    },
                }
            )
            checks.append(("hook_tool_gate_allow_summary", r_allow.get("decision") == "allow", str(r_allow.get("decision"))))

            r_stop = _invoke_hook(
                {
                    "hookEventName": "Stop",
                    "conversationId": "doctor-root-0001",
                    "modelName": "Gemini Neon (XHigh)",
                    "terminationReason": "NO_TOOL_CALL",
                }
            )
            checks.append(("hook_stop_queue", r_stop.get("decision") == "stop", "queued PAUSED_AWAITING_RESUME"))
        except Exception as exc:
            checks.append(("hook_simulation", False, str(exc)))

    all_ok = all(ok for _, ok, _ in checks)
    if args.json:
        print(json.dumps({"ok": all_ok, "checks": [{"name": n, "ok": o, "detail": d} for n, o, d in checks]}, ensure_ascii=False, indent=2))
    else:
        print("=== QuotaPulse (quota-guard) Doctor ===")
        for name, ok, detail in checks:
            mark = "PASS" if ok else "FAIL"
            print(f"  [{mark}] {name}: {detail}")
        print(f"Overall: {'PASS' if all_ok else 'FAIL'}")
    return 0 if all_ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="AGY-QuotaGuard CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Show live quota signal & resume queue")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_probe = sub.add_parser("probe", help="Force one live agy usage probe and update lease.json")
    p_probe.add_argument("--dry-run-resume", action="store_true")
    p_probe.add_argument("--verbose", action="store_true")
    p_probe.add_argument("--json", action="store_true")
    p_probe.set_defaults(func=cmd_probe)

    p_arm = sub.add_parser("arm", help="Arm strict dead-man's-switch protection")
    p_arm.add_argument("--no-probe", action="store_true")
    p_arm.set_defaults(func=cmd_arm)

    p_disarm = sub.add_parser("disarm", help="Disarm protection (hooks fail open)")
    p_disarm.set_defaults(func=cmd_disarm)

    p_cfg = sub.add_parser("config", help="Update thresholds or settings")
    p_cfg.add_argument("--group", default="gemini", choices=["gemini", "3p"])
    p_cfg.add_argument("--stop-5h", type=float)
    p_cfg.add_argument("--hard-stop-5h", type=float)
    p_cfg.add_argument("--resume-5h", type=float)
    p_cfg.add_argument("--stop-weekly", type=float)
    p_cfg.add_argument("--hard-stop-weekly", type=float)
    p_cfg.add_argument("--resume-weekly", type=float)
    p_cfg.add_argument("--poll-interval", type=int)
    p_cfg.add_argument("--lease-ttl", type=int)
    p_cfg.add_argument("--compact-tokens", type=int)
    p_cfg.add_argument("--agy-bin", type=str)
    p_cfg.set_defaults(func=cmd_config)

    p_watch = sub.add_parser("watch", help="Enable or disable auto-resume for a specific conversation")
    p_watch.add_argument("conversation_id")
    p_watch.add_argument("--disable", action="store_true")
    p_watch.set_defaults(func=cmd_watch_session)

    p_doc = sub.add_parser("doctor", help="Run full self-diagnostics")
    p_doc.add_argument("--offline", action="store_true", help="Skip live agy usage probe")
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=cmd_doctor)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
