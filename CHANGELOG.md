# Changelog

All notable changes to **QuotaPulse** (`quota-guard`) are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-28

Initial public release of **QuotaPulse** — dead-man's-switch quota watchdog, graceful stop-and-summarize hooks, and automatic resume for Antigravity.

### Added
- **Zero-Token Quota Polling (`scripts/quota_core.py`)**: Parses exact `remaining_fraction` and UTC `reset_time` from `agy usage --json` across both `Gemini Models` and `Claude and GPT models`, with cross-platform file locking (`msvcrt` / `fcntl`) and atomic JSON persistence.
- **Dead-Man's-Switch Lifecycle Hooks (`scripts/quota_hook.py`, `hooks.json`)**: Implements `SessionStart`, `PreInvocation`, `PreToolUse`, and `Stop` hooks with strict Antigravity protojson output, fail-open crash isolation, tool gating during `DRAIN`, and `terminationBehavior: "terminate"` on hard-stop floor or exhausted summary budget.
- **Watchdog & Deterministic Auto-Resume (`scripts/quota_watchdog.py`)**: Issues TTL-bounded heartbeat leases, backs off polling during pauses until 2 minutes before `reset_time`, checks live `ConversationService/GetConversation` idle state, prepends `/compact` when active context in `transcript.jsonl` is `>= 150,000` tokens, and wakes paused root conversations idempotently via `agentapi send-message --as-user`.
- **Operations CLI & Atomic Cross-Platform Installer (`scripts/quota_ctl.py`, `scripts/install_plugin.py`)**: Full `status`, `probe`, `arm`, `disarm`, `config`, `watch`, and `doctor` subcommands; atomic plugin installer/uninstaller with local IANA timezone auto-detection and `sidecar.json` generator; standalone daemon helpers (`start_watchdog.ps1` and `start_watchdog.sh`).
- **Safe First-Install Default**: Ships with `armed: false` by default so fresh users are never locked out before enabling the `Quota Guard Watchdog` automation.
- **Test Suite & Multi-OS CI (`tests/test_quota_guard.py`, `.github/workflows/ci.yml`)**: Full isolated unit & end-to-end simulation test suite verified across Linux, macOS, and Windows.
