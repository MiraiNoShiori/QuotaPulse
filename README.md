# QuotaPulse

<p align="center">
  <strong>Dead-man's-switch quota watchdog, graceful stop-and-summarize hooks, and zero-touch auto-resume for Antigravity.</strong>
</p>

<p align="center">
  <a href="https://github.com/MiraiNoShiori/QuotaPulse/actions/workflows/ci.yml">
    <img src="https://github.com/MiraiNoShiori/QuotaPulse/actions/workflows/ci.yml/badge.svg" alt="CI">
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/github/license/MiraiNoShiori/QuotaPulse" alt="License">
  </a>
  <img src="https://img.shields.io/badge/python-3.9%2B-blue" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/dependencies-zero%20stdlib%20only-brightgreen" alt="Zero Dependencies">
</p>

<p align="center">
  English | <a href="./README.zh-CN.md">简体中文</a> | <a href="./CHANGELOG.md">Changelog</a>
</p>

---

**QuotaPulse** (Antigravity plugin `quota-guard`) keeps long-running autonomous agent sessions from crashing mid-task when 5-hour or weekly quotas run dry.

A lightweight background watchdog polls real account quota percentages via `agy usage --json` (**0 tokens consumed**) and renews a TTL-bounded heartbeat lease. The moment quota crosses your soft-stop threshold—or the heartbeat pulse disappears—lifecycle hooks smoothly lock heavy tools, let the agent spend its last buffer writing a structured breakpoint summary, park the session, wait intelligently until the exact `reset_time`, and automatically wake the original conversation via `agentapi` (prepending `/compact` when active context exceeds `150,000` tokens) so work continues with zero manual `"continue"` prompts.

## Why QuotaPulse

- **Zero-token real-time telemetry**: Reads exact `remaining_fraction` and UTC `reset_time` for both `Gemini Models` (`gemini-5h`, `gemini-weekly`) and `Claude and GPT models` (`3p-5h`, `3p-weekly`) directly from the official `agy` CLI.
- **Dead-man's-switch heartbeat lease**: Renews `~/.gemini/quota-guard/lease.json` every `120s` with a `360s` TTL. If quota drops below threshold—or the watchdog stops—the allow-work signal vanishes immediately.
- **Two-stage graceful landing (`DRAIN` -> `HARD_STOP`)**:
  - **Soft stop (`5h <= 10%` or `weekly <= 2%`)**: `PreToolUse` denies new business edits, commands, and subagent spawns while allowing read-only inspection and writing `QUOTA_RESUME_SUMMARY_<id>.md`. `PreInvocation` gives the root agent up to 2 turns (and subagents 1 turn) to checkpoint cleanly and stop.
  - **Hard stop (`5h <= 4%` or `weekly <= 1%`)**: `PreInvocation` returns `terminationBehavior: "terminate"` immediately to protect remaining reserve quota.
- **Hysteresis + smart reset-time backoff**: Stays paused until recovery (`5h >= 25%` and `weekly >= 10%`) to prevent flapping, and skips `agy` polling during long pauses until 2 minutes before `reset_time`.
- **Zero-touch auto-resume with `/compact`**: Once quota recovers and `ConversationService/GetConversation` confirms the root session is idle, dispatches `agentapi send-message --as-user` exactly once per reset cycle—automatically prepending `/compact` when `transcript.jsonl` reports `>= 150,000` active context tokens.
- **Pure Python standard library**: Zero third-party packages; cross-platform file locking (`msvcrt` on Windows, `fcntl` on macOS/Linux) and atomic installs.

## Architecture

```mermaid
flowchart LR
    AGY["agy usage --json (0 tokens)"] --> WD["quota_watchdog.py (Cron Sidecar / Daemon)"]
    WD -->|Renew every 120s, TTL 360s| LEASE[("~/.gemini/quota-guard/lease.json")]
    LEASE --> HOOK["quota_hook.py (SessionStart / PreInvocation / PreToolUse / Stop)"]
    HOOK -->|DRAIN: lock heavy tools, write summary| AGENT["Antigravity Root & Subagent Sessions"]
    HOOK -->|Stop: register PAUSED_AWAITING_RESUME| SESS[("~/.gemini/quota-guard/sessions.json")]
    SESS --> WD
    WD -->|Backoff until reset_time, check IDLE & tokens >= 150k| API["agentapi send-message --as-user"]
    API -->|/compact + AUTO-RESUME| AGENT
```

## Prerequisites

- **Antigravity** installed with official `agy` CLI (`agy usage --json` authenticated) and `agentapi` available (`~/.gemini/bin/agy` and `~/.gemini/antigravity/bin/agentapi`).
- **Python 3.9+** (standard library only, no `pip install` needed).

## Quick Start

> [!IMPORTANT]
> New installs start **`armed = false`** by design so you are never accidentally locked out before enabling the background watchdog. Follow the 3 steps below in order.

### 1. Install the Plugin & Scheduled Sidecar

```bash
git clone https://github.com/MiraiNoShiori/QuotaPulse.git
cd QuotaPulse

# macOS / Linux (auto-detects local IANA timezone; pass --cron-tz to override)
python3 -X utf8 scripts/install_plugin.py

# Windows (PowerShell)
python -X utf8 scripts/install_plugin.py
```

This atomically installs the plugin into `~/.gemini/config/plugins/quota-guard/` and writes the Antigravity Scheduled Automation manifest to `~/.gemini/config/sidecars/quota-guard-watchdog/sidecar.json` (which starts **DISABLED** per Antigravity policy).

### 2. Enable the Watchdog

- **Recommended (Antigravity Scheduled Automation)**: Open Antigravity's **Automations** dashboard and click **Enable** on **`Quota Guard Watchdog`** (runs every 2 minutes).
- **Alternative (Standalone foreground daemon)**:
  - Windows: `.\scripts\start_watchdog.ps1`
  - macOS / Linux: `bash scripts/start_watchdog.sh`

### 3. Arm Protection & Verify

Once the watchdog is enabled and renewing leases, arm strict protection:

```bash
# macOS / Linux
python3 -X utf8 ~/.gemini/config/plugins/quota-guard/scripts/quota_ctl.py arm
python3 -X utf8 ~/.gemini/config/plugins/quota-guard/scripts/quota_ctl.py status
python3 -X utf8 ~/.gemini/config/plugins/quota-guard/scripts/quota_ctl.py doctor

# Windows (PowerShell)
python -X utf8 "$HOME\.gemini\config\plugins\quota-guard\scripts\quota_ctl.py" arm
python -X utf8 "$HOME\.gemini\config\plugins\quota-guard\scripts\quota_ctl.py" status
python -X utf8 "$HOME\.gemini\config\plugins\quota-guard\scripts\quota_ctl.py" doctor
```

## Default Thresholds & Configuration

All runtime state is stored under `~/.gemini/quota-guard/` (`config.json`, `lease.json`, `sessions.json`, `events.jsonl`, `watchdog.log`), completely separate from the plugin code.

| Setting | Default | Description |
| --- | --- | --- |
| `armed` | `false` | Safety default until you enable the watchdog and run `quota_ctl.py arm` |
| `stop_5h_pct` | `10.0%` | 5-hour quota soft-stop (enter `DRAIN`, write progress summary) |
| `hard_stop_5h_pct` | `4.0%` | 5-hour quota hard-stop (`terminationBehavior: "terminate"`) |
| `resume_5h_pct` | `25.0%` | 5-hour hysteresis recovery threshold for automatic resume |
| `stop_weekly_pct` | `2.0%` | Weekly quota soft-stop (`hard_stop: 1.0%`, `resume: 10.0%`) |
| `compact_token_threshold` | `150,000` | Prepend `/compact` on auto-resume when active context `>=` threshold |
| `poll_interval_sec` | `120` | Active polling cadence in seconds (backs off automatically while paused) |
| `lease_ttl_sec` | `360` | Dead-man's-switch heartbeat TTL in seconds |

### CLI Reference (`quota_ctl.py`)

```bash
# View real-time remaining percentages, local reset times, lease TTL, and resume queue
python3 -X utf8 scripts/quota_ctl.py status [--json]

# Force one immediate agy usage --json probe (0 tokens)
python3 -X utf8 scripts/quota_ctl.py probe

# Arm or disarm enforcement (disarmed hooks fail open immediately)
python3 -X utf8 scripts/quota_ctl.py arm
python3 -X utf8 scripts/quota_ctl.py disarm

# Customize thresholds (supports --group gemini|3p)
python3 -X utf8 scripts/quota_ctl.py config \
  --stop-5h 10 --hard-stop-5h 4 --resume-5h 25 \
  --stop-weekly 2 --compact-tokens 150000

# Opt a specific conversation out of auto-resume
python3 -X utf8 scripts/quota_ctl.py watch <conversation-id> --disable

# Run self-diagnostics (--offline skips live agy CLI call)
python3 -X utf8 scripts/quota_ctl.py doctor [--offline]
```

## Development & Testing

```bash
# Run full unit & end-to-end simulation test suite (zero external side effects)
python3 -X utf8 -m unittest discover -s tests -v

# Run offline hook protojson & tool-gate diagnostics
python3 -X utf8 scripts/quota_ctl.py doctor --offline
```

## Uninstall

```bash
python3 -X utf8 scripts/quota_ctl.py disarm
python3 -X utf8 scripts/install_plugin.py --uninstall
```

Runtime logs and configuration in `~/.gemini/quota-guard/` are preserved unless you remove that directory manually.

## License

MIT — see [LICENSE](LICENSE).
