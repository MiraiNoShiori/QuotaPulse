#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comprehensive unit & integration tests for AGY-QuotaGuard (zero external side effects)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple

SRC_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SRC_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SRC_SCRIPTS))

import install_plugin as installer  # noqa: E402
import quota_core as core  # noqa: E402
import quota_hook as hook  # noqa: E402
import quota_watchdog as watchdog  # noqa: E402


SAMPLE_AGY_JSON = json.dumps(
    {
        "conversation_id": "",
        "status": "SUCCESS",
        "duration_seconds": 0,
        "num_turns": 0,
        "usage": {"total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Gemini Neon, Carbon, Helium, Hydrogen",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0.677660644,
                                "reset_time": "2026-12-28T02:51:51Z",
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 0.497901678,
                                "reset_time": "2026-12-27T23:58:24Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Claude Opus 5.5, Sonnet 5.5",
                        "buckets": [
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0},
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1.0},
                        ],
                    },
                ]
            },
        },
    }
)


def _make_usage(gem_5h: float, gem_wk: float, reset_5h: str, reset_wk: str, p3_5h: float = 1.0, p3_wk: float = 1.0) -> Dict[str, Any]:
    raw = json.dumps(
        {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-5h", "window": "5h", "remaining_fraction": gem_5h, "reset_time": reset_5h},
                                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": gem_wk, "reset_time": reset_wk},
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"id": "3p-5h", "window": "5h", "remaining_fraction": p3_5h, "reset_time": ""},
                                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": p3_wk, "reset_time": ""},
                            ],
                        },
                    ]
                },
            },
        }
    )
    return core.parse_agy_usage_json(raw)


class TestQuotaCoreAndParser(unittest.TestCase):
    def test_parse_real_agy_usage_json(self) -> None:
        parsed = core.parse_agy_usage_json(SAMPLE_AGY_JSON)
        self.assertEqual(parsed["status"], "SUCCESS")
        b5 = parsed["buckets"]["gemini-5h"]
        bw = parsed["buckets"]["gemini-weekly"]
        self.assertAlmostEqual(b5["remaining_pct"], 49.79, places=2)
        self.assertAlmostEqual(bw["remaining_pct"], 67.77, places=2)
        self.assertEqual(b5["reset_time"], "2026-12-27T23:58:24Z")
        self.assertGreater(b5["reset_epoch"], 0)
        self.assertEqual(parsed["buckets"]["3p-5h"]["remaining_pct"], 100.0)

    def test_model_group_mapping(self) -> None:
        self.assertEqual(core.resolve_model_group("Gemini Neon (XHigh)"), "gemini")
        self.assertEqual(core.resolve_model_group("Orchestrator (Neon)"), "gemini")
        self.assertEqual(core.resolve_model_group("Claude Opus 5.5"), "3p")
        self.assertEqual(core.resolve_model_group("gpt-5"), "3p")
        self.assertEqual(core.resolve_model_group(""), "gemini")

    def test_hysteresis_and_thresholds(self) -> None:
        cfg = core.DEFAULT_CONFIG["groups"]["gemini"]
        now_ts = 1_800_000_000.0
        r5 = core.now_utc_iso(now_ts + 3600)
        rw = core.now_utc_iso(now_ts + 86400)

        # Healthy at 11% (> 10% stop)
        e1 = core.compute_group_lease_entry("gemini", cfg, _make_usage(0.11, 0.50, r5, rw)["buckets"], None, now_ts)
        self.assertTrue(e1["signal_active"])
        self.assertEqual(e1["state"], "RUNNING")

        # Drops to 10.0% => PAUSED (soft drain)
        e2 = core.compute_group_lease_entry("gemini", cfg, _make_usage(0.10, 0.50, r5, rw)["buckets"], e1, now_ts + 60)
        self.assertFalse(e2["signal_active"])
        self.assertEqual(e2["state"], "PAUSED")
        self.assertEqual(e2["reason"], "5h_below_stop")

        # Recovers slightly to 18% (< 25% resume hysteresis) => MUST stay PAUSED
        e3 = core.compute_group_lease_entry("gemini", cfg, _make_usage(0.18, 0.50, r5, rw)["buckets"], e2, now_ts + 120)
        self.assertFalse(e3["signal_active"])
        self.assertEqual(e3["state"], "PAUSED")
        self.assertEqual(e3["reason"], "5h_hysteresis_hold")

        # Recovers to 25% => RUNNING again!
        e4 = core.compute_group_lease_entry("gemini", cfg, _make_usage(0.25, 0.50, r5, rw)["buckets"], e3, now_ts + 180)
        self.assertTrue(e4["signal_active"])
        self.assertEqual(e4["state"], "RUNNING")

        # Drops to 4.0% => HARD_STOP
        e5 = core.compute_group_lease_entry("gemini", cfg, _make_usage(0.04, 0.50, r5, rw)["buckets"], e4, now_ts + 240)
        self.assertFalse(e5["signal_active"])
        self.assertEqual(e5["state"], "HARD_STOP")
        self.assertEqual(e5["reason"], "5h_below_hard_stop")

        # Weekly <= 2.0% => PAUSED even if 5h is 80%
        e6 = core.compute_group_lease_entry("gemini", cfg, _make_usage(0.80, 0.02, r5, rw)["buckets"], e4, now_ts + 300)
        self.assertFalse(e6["signal_active"])
        self.assertEqual(e6["state"], "PAUSED")
        self.assertEqual(e6["reason"], "weekly_below_stop")

    def test_default_config_starts_disarmed_for_safe_first_install(self) -> None:
        self.assertFalse(core.DEFAULT_CONFIG["armed"])
        v = core.evaluate_signal(None, core.DEFAULT_CONFIG, "Gemini Neon")
        self.assertTrue(v["signal_active"])
        self.assertEqual(v["phase"], "UNARMED")

    def test_deadman_ttl_expiration(self) -> None:
        cfg = dict(core.DEFAULT_CONFIG, armed=True)
        now_ts = 1_800_000_000.0
        lease = {
            "issued_at_epoch": now_ts - 500,
            "expires_at_epoch": now_ts - 10,  # Expired!
            "groups": {"gemini": {"state": "RUNNING", "signal_active": True, "five_hour_pct": 80.0, "weekly_pct": 80.0}},
        }
        v = core.evaluate_signal(lease, cfg, "Gemini Neon", now_ts=now_ts)
        self.assertFalse(v["signal_active"])
        self.assertEqual(v["phase"], "LEASE_EXPIRED")

        # When disarmed, expired lease fails open cleanly
        cfg_off = dict(cfg, armed=False)
        v_off = core.evaluate_signal(lease, cfg_off, "Gemini Neon", now_ts=now_ts)
        self.assertTrue(v_off["signal_active"])
        self.assertEqual(v_off["phase"], "UNARMED")


class TestHooksAndWatchdogEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="qg_test_")
        self.data_dir = Path(self.tmp.name) / "qg_home"
        self.ws_dir = Path(self.tmp.name) / "workspace"
        self.art_dir = Path(self.tmp.name) / "artifacts"
        self.ws_dir.mkdir(parents=True, exist_ok=True)
        self.art_dir.mkdir(parents=True, exist_ok=True)
        armed_cfg = dict(core.DEFAULT_CONFIG, armed=True)
        core.save_config(armed_cfg, self.data_dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_transcript(self, input_tokens: int, cache_tokens: int) -> Path:
        tpath = self.art_dir / "transcript.jsonl"
        lines = [
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Upgrade Takt"}),
            json.dumps(
                {
                    "step_index": 12,
                    "type": "PLANNER_RESPONSE",
                    "input_tokens": input_tokens,
                    "cache_read_tokens": cache_tokens,
                    "output_tokens": 1200,
                }
            ),
        ]
        tpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return tpath

    def test_full_drain_tool_gate_backoff_and_auto_resume_with_compact(self) -> None:
        now_ts = 1_800_000_000.0
        reset_5h = core.now_utc_iso(now_ts + 3600)
        reset_wk = core.now_utc_iso(now_ts + 86400)
        tpath = self._write_transcript(input_tokens=45000, cache_tokens=115000)  # 160,000 >= 150,000 -> triggers /compact!

        # 1. Watchdog probes 9.5% 5h -> signal vanishes (PAUSED)
        calls = {"fetch": 0}

        def fetch_low(_cfg: Dict[str, Any]) -> Dict[str, Any]:
            calls["fetch"] += 1
            return _make_usage(0.095, 0.55, reset_5h, reset_wk)

        r1 = watchdog.run_tick(
            data_dir=self.data_dir,
            force_probe=True,
            now_ts=now_ts,
            usage_fetcher=fetch_low,
        )
        self.assertTrue(r1["ok"])
        self.assertEqual(calls["fetch"], 1)
        self.assertFalse(r1["lease"]["groups"]["gemini"]["signal_active"])

        # 2. Root conversation hits PreInvocation -> gets STOP SIGNAL (DRAINING #1)
        cfg = core.load_config(self.data_dir)
        lease = core.load_lease(self.data_dir)
        sdoc = core.load_sessions(self.data_dir)
        # Pre-seed root metadata so no external agentapi call is needed in unit test
        sdoc["sessions"]["root-conv-1111"] = {
            "conversation_id": "root-conv-1111",
            "state": "ACTIVE",
            "auto_resume": True,
            "is_subagent": False,
            "parent_conversation_id": "",
            "drain_invocations": 0,
            "drain_notice_cycle": "",
            "resumed_cycles": [],
            "active_context_tokens": 0,
        }
        # Pre-seed subagent
        sdoc["sessions"]["sub-conv-2222"] = {
            "conversation_id": "sub-conv-2222",
            "state": "ACTIVE",
            "auto_resume": False,
            "is_subagent": True,
            "parent_conversation_id": "root-conv-1111",
            "drain_invocations": 0,
            "drain_notice_cycle": "",
            "resumed_cycles": [],
            "active_context_tokens": 0,
        }

        payload_root = {
            "hookEventName": "PreInvocation",
            "conversationId": "root-conv-1111",
            "modelName": "Gemini Neon (XHigh)",
            "workspacePaths": [str(self.ws_dir)],
            "artifactDirectoryPath": str(self.art_dir),
            "transcriptPath": str(tpath),
            "invocationNum": 1,
        }
        # Evaluate using current now_ts by shifting lease issued/expires to live time
        live_now = core.now_epoch()
        lease["issued_at_epoch"] = live_now
        lease["expires_at_epoch"] = live_now + 360
        core.save_lease(lease, self.data_dir)

        out_pre1 = hook.handle_pre_invocation(payload_root, cfg, lease, sdoc, self.data_dir)
        self.assertIn("injectSteps", out_pre1)
        self.assertNotIn("terminationBehavior", out_pre1)
        self.assertIn("QuotaGuard STOP SIGNAL", out_pre1["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertIn("/compact", out_pre1["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(sdoc["sessions"]["root-conv-1111"]["active_context_tokens"], 160000)

        # 3. PreToolUse denies business edit and invoke_subagent, allows writing RESUME_SUMMARY & quota_ctl
        out_deny_sub = hook.handle_pre_tool_use(
            {**payload_root, "hookEventName": "PreToolUse", "toolCall": {"id": "1", "name": "invoke_subagent", "args": {}}},
            cfg,
            lease,
            sdoc,
            self.data_dir,
        )
        self.assertEqual(out_deny_sub["decision"], "deny")

        out_deny_biz = hook.handle_pre_tool_use(
            {
                **payload_root,
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "2", "name": "edit_file", "args": {"Path": str(self.ws_dir / "main.go")}},
            },
            cfg,
            lease,
            sdoc,
            self.data_dir,
        )
        self.assertEqual(out_deny_biz["decision"], "deny")

        out_allow_sum = hook.handle_pre_tool_use(
            {
                **payload_root,
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "id": "3",
                    "name": "write_file",
                    "args": {"Path": sdoc["sessions"]["root-conv-1111"]["resume_summary_path"]},
                },
            },
            cfg,
            lease,
            sdoc,
            self.data_dir,
        )
        self.assertEqual(out_allow_sum["decision"], "allow")

        out_allow_ctl = hook.handle_pre_tool_use(
            {
                **payload_root,
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "4", "name": "run_command", "args": {"CommandLine": "python quota_ctl.py status"}},
            },
            cfg,
            lease,
            sdoc,
            self.data_dir,
        )
        self.assertEqual(out_allow_ctl["decision"], "allow")

        # 4. Second PreInvocation allowed as final summary turn; third PreInvocation hard-terminates!
        out_pre2 = hook.handle_pre_invocation(payload_root, cfg, lease, sdoc, self.data_dir)
        self.assertIn("FINAL SUMMARY TURN", out_pre2["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertNotIn("terminationBehavior", out_pre2)

        out_pre3 = hook.handle_pre_invocation(payload_root, cfg, lease, sdoc, self.data_dir)
        self.assertEqual(out_pre3.get("terminationBehavior"), "terminate")

        # 5. Subagent gets 1 summary turn then terminates, and send_message is allowed for subagent
        payload_sub = {
            "hookEventName": "PreInvocation",
            "conversationId": "sub-conv-2222",
            "modelName": "Gemini Neon (XHigh)",
            "workspacePaths": [str(self.ws_dir)],
        }
        out_sub1 = hook.handle_pre_invocation(payload_sub, cfg, lease, sdoc, self.data_dir)
        self.assertIn("Subagent", out_sub1["injectSteps"][0]["systemMessage"]["systemMessage"])
        out_sub_msg = hook.handle_pre_tool_use(
            {**payload_sub, "hookEventName": "PreToolUse", "toolCall": {"id": "s1", "name": "send_message", "args": {}}},
            cfg,
            lease,
            sdoc,
            self.data_dir,
        )
        self.assertEqual(out_sub_msg["decision"], "allow")
        out_sub2 = hook.handle_pre_invocation(payload_sub, cfg, lease, sdoc, self.data_dir)
        self.assertEqual(out_sub2.get("terminationBehavior"), "terminate")

        # 6. Stop hook marks both as PAUSED_AWAITING_RESUME
        hook.handle_stop({**payload_root, "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}, cfg, lease, sdoc, self.data_dir)
        hook.handle_stop({**payload_sub, "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}, cfg, lease, sdoc, self.data_dir)
        core.save_sessions(sdoc, self.data_dir)
        self.assertEqual(sdoc["sessions"]["root-conv-1111"]["state"], "PAUSED_AWAITING_RESUME")

        # 7. Watchdog tick during mid-pause (1800s before reset) => smart backoff skips agy probe!
        r_backoff = watchdog.run_tick(
            data_dir=self.data_dir,
            force_probe=False,
            now_ts=now_ts + 1800,
            usage_fetcher=fetch_low,
        )
        self.assertTrue(r_backoff["skipped_backoff"])
        self.assertEqual(calls["fetch"], 1)  # Did NOT poll agy again!

        # 8. After reset_5h passes, watchdog probes 100% 5h -> checks IDLE -> dispatches /compact auto-resume ONLY to root!
        dispatched: List[Tuple[str, str]] = []

        def fetch_recovered(_cfg: Dict[str, Any]) -> Dict[str, Any]:
            calls["fetch"] += 1
            return _make_usage(1.0, 0.55, core.now_utc_iso(now_ts + 3600 + 18000), reset_wk)

        def fake_dispatch(cid: str, prompt: str, _cfg: Dict[str, Any], dry_run: bool) -> Tuple[bool, str]:
            dispatched.append((cid, prompt))
            return True, "SENT"

        # First try while busy -> must skip!
        r_busy = watchdog.run_tick(
            data_dir=self.data_dir,
            force_probe=False,
            now_ts=now_ts + 3620,
            usage_fetcher=fetch_recovered,
            run_state_checker=lambda _cid: "RUN_STATE_RUNNING",
            resume_dispatcher=fake_dispatch,
        )
        self.assertEqual(len(dispatched), 0)
        self.assertEqual(r_busy["resumed"][0]["status"], "skipped_busy")

        # Now IDLE -> dispatches ONCE with /compact prefix, skips subagent!
        r_idle = watchdog.run_tick(
            data_dir=self.data_dir,
            force_probe=False,
            now_ts=now_ts + 3650,
            usage_fetcher=fetch_recovered,
            run_state_checker=lambda _cid: "RUN_STATE_IDLE",
            resume_dispatcher=fake_dispatch,
        )
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][0], "root-conv-1111")
        self.assertTrue(dispatched[0][1].startswith("/compact "))
        self.assertIn("QuotaGuard AUTO-RESUME", dispatched[0][1])
        self.assertEqual(r_idle["resumed"][0]["status"], "resumed")
        self.assertTrue(r_idle["resumed"][0]["used_compact"])

        # Subsequent tick must NOT double-fire (idempotency)!
        r_again = watchdog.run_tick(
            data_dir=self.data_dir,
            force_probe=False,
            now_ts=now_ts + 3770,
            usage_fetcher=fetch_recovered,
            run_state_checker=lambda _cid: "RUN_STATE_IDLE",
            resume_dispatcher=fake_dispatch,
        )
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(len(r_again["resumed"]), 0)

    def test_low_context_resume_without_compact(self) -> None:
        tpath = self._write_transcript(input_tokens=12000, cache_tokens=30000)  # 42,000 < 150,000
        sess = {
            "conversation_id": "root-small",
            "transcript_path": str(tpath),
            "active_context_tokens": 0,
            "resume_summary_path": str(self.art_dir / "SUMMARY.md"),
        }
        g = {"five_hour_pct": 100.0, "weekly_pct": 70.0}
        prompt, used_compact, tokens = watchdog.build_resume_prompt(sess, g, core.DEFAULT_CONFIG)
        self.assertFalse(used_compact)
        self.assertEqual(tokens, 42000)
        self.assertFalse(prompt.startswith("/compact"))
        self.assertIn("[QuotaGuard AUTO-RESUME]", prompt)

    def test_hook_subprocess_fail_safe_and_protojson_schema(self) -> None:
        env = dict(os.environ)
        env["QUOTA_GUARD_HOME"] = str(self.data_dir)
        # Send malformed JSON -> must still exit 0 and return {}
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", str(SRC_SCRIPTS / "quota_hook.py")],
            input="{broken",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=8,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), {})

    def test_install_and_uninstall_roundtrip_isolated(self) -> None:
        src_root = SRC_SCRIPTS.parent
        dst_plugin = Path(self.tmp.name) / "plugins" / "quota-guard"
        dst_sidecar = Path(self.tmp.name) / "sidecars" / "quota-guard-watchdog"

        rc_install = installer.install(
            src_dir=src_root,
            dst_dir=dst_plugin,
            sidecar_dir=dst_sidecar,
            cron_tz="UTC",
            run_doctor=True,
        )
        self.assertEqual(rc_install, 0)
        self.assertTrue((dst_plugin / "plugin.json").is_file())
        self.assertTrue((dst_plugin / "hooks.json").is_file())
        self.assertTrue((dst_sidecar / "sidecar.json").is_file())

        sc_data = json.loads((dst_sidecar / "sidecar.json").read_text(encoding="utf-8"))
        self.assertEqual(sc_data["builtin"], "schedule")
        self.assertTrue(sc_data["args"][0].startswith("CRON_TZ=UTC "))

        rc_uninstall = installer.uninstall(dst_dir=dst_plugin, sidecar_dir=dst_sidecar)
        self.assertEqual(rc_uninstall, 0)
        self.assertFalse(dst_plugin.exists())
        self.assertFalse(dst_sidecar.exists())

    def test_doctor_offline_succeeds_without_agy_or_agentapi(self) -> None:
        env = dict(os.environ)
        env["QUOTA_GUARD_HOME"] = str(self.data_dir)
        env["HOME"] = str(self.tmp.name)
        env["USERPROFILE"] = str(self.tmp.name)
        env["LOCALAPPDATA"] = str(self.tmp.name)
        env["PATH"] = ""
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(SRC_SCRIPTS / "quota_ctl.py"), "doctor", "--offline", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])


if __name__ == "__main__":
    unittest.main()
