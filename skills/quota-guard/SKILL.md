---
name: quota-guard
description: >-
  Real-time Antigravity 5h/weekly quota watchdog, heartbeat lease monitor, graceful stop-and-summarize
  circuit breaker, and automatic resume (with /compact when context >= 150k tokens) powered by `agy usage --json`
  and `agentapi`. Use when checking live quota percentages, arming/disarming quota protection, tuning stop/resume
  thresholds, inspecting the auto-resume queue, or running QuotaPulse diagnostics.
---

# QuotaPulse (`quota-guard`) — Real-Time Watchdog & Auto-Resume

`QuotaPulse` polls real 5-hour and weekly Antigravity account quotas via `agy usage --json` (`0 tokens` consumed), maintains a TTL-bounded heartbeat lease in `~/.gemini/quota-guard/lease.json`, triggers graceful stop-and-summarize hooks (`PreInvocation` + `PreToolUse` + `Stop`) the moment quota drops below threshold or the watchdog pulse vanishes, and automatically wakes paused root sessions via `agentapi send-message --as-user` (automatically prepending `/compact` when active context is `>= 150,000` tokens) once quota recovers.

## Default Thresholds

- First-install safety default: `armed = false` (enable the `Quota Guard Watchdog` scheduled automation or standalone daemon first, then run `quota_ctl.py arm`)
- 5-hour soft-stop (drain & summarize): `<= 10%`
- 5-hour hard-stop (immediate terminate): `<= 4%`
- 5-hour recovery hysteresis (auto-resume): `>= 25%`
- Weekly soft-stop: `<= 2%` (hard-stop `<= 1%`, recovery `>= 10%`)
- Auto `/compact` threshold on resume: `>= 150,000` active context tokens
- Active poll interval: `120s`, heartbeat lease TTL: `360s`

## CLI Commands

Locate `scripts/quota_ctl.py` inside the installed plugin directory (`~/.gemini/config/plugins/quota-guard/scripts/quota_ctl.py`, or inside your cloned `QuotaPulse` repository):

```bash
# Inspect real percentages, local reset times, lease TTL, and resume queue
python3 -X utf8 ~/.gemini/config/plugins/quota-guard/scripts/quota_ctl.py status

# Force one live probe via agy usage --json (0 tokens)
python3 -X utf8 ~/.gemini/config/plugins/quota-guard/scripts/quota_ctl.py probe

# Arm / disarm strict dead-man's-switch protection
python3 -X utf8 ~/.gemini/config/plugins/quota-guard/scripts/quota_ctl.py arm
python3 -X utf8 ~/.gemini/config/plugins/quota-guard/scripts/quota_ctl.py disarm

# Customize thresholds
python3 -X utf8 ~/.gemini/config/plugins/quota-guard/scripts/quota_ctl.py config \
  --stop-5h 10 --hard-stop-5h 4 --resume-5h 25 --stop-weekly 2 --compact-tokens 150000

# Exclude or re-enable auto-resume for a specific conversation
python3 -X utf8 ~/.gemini/config/plugins/quota-guard/scripts/quota_ctl.py watch <conversation-id> --disable

# Run full self-diagnostics (agy CLI, agentapi, hook protojson simulation)
python3 -X utf8 ~/.gemini/config/plugins/quota-guard/scripts/quota_ctl.py doctor
```

On Windows PowerShell, replace `python3` with `python` and `~` with `$HOME`.
