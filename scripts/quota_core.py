#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Core storage, locking, agy usage parser, and dead-man's-switch signal evaluation for AGY-QuotaGuard."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

try:
    import msvcrt  # type: ignore
except ImportError:
    msvcrt = None  # type: ignore

try:
    import fcntl  # type: ignore
except ImportError:
    fcntl = None  # type: ignore


DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 1,
    "armed": False,
    "agy_bin": "",
    "agentapi_bin": "",
    "poll_interval_sec": 120,
    "lease_ttl_sec": 360,
    "paused_backoff_lead_sec": 120,
    "resume_grace_sec": 15,
    "compact_token_threshold": 150000,
    "max_drain_invocations": 2,
    "max_subagent_drain_invocations": 1,
    "auto_resume_enabled": True,
    "auto_resume_subagents": False,
    "groups": {
        "gemini": {
            "label": "Gemini Models",
            "bucket_5h": "gemini-5h",
            "bucket_weekly": "gemini-weekly",
            "stop_5h_pct": 10.0,
            "hard_stop_5h_pct": 4.0,
            "resume_5h_pct": 25.0,
            "stop_weekly_pct": 2.0,
            "hard_stop_weekly_pct": 1.0,
            "resume_weekly_pct": 10.0,
        },
        "3p": {
            "label": "Claude and GPT models",
            "bucket_5h": "3p-5h",
            "bucket_weekly": "3p-weekly",
            "stop_5h_pct": 10.0,
            "hard_stop_5h_pct": 4.0,
            "resume_5h_pct": 25.0,
            "stop_weekly_pct": 2.0,
            "hard_stop_weekly_pct": 1.0,
            "resume_weekly_pct": 10.0,
        },
    },
}

_PROCESS_RLOCK = threading.RLock()
_ACTIVE_LOCK_DEPTH: Dict[str, int] = {}

QUOTA_ERROR_KEYWORDS = (
    "quota",
    "rate limit",
    "rate_limit",
    "resource_exhausted",
    "429",
    "limit reached",
    "exhausted",
    "额度",
    "限流",
)


def now_epoch() -> float:
    return time.time()


def now_iso(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else now_epoch(), tz=timezone.utc).astimezone()
    return dt.isoformat(timespec="seconds")


def now_utc_iso(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else now_epoch(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_epoch(iso_str: str) -> float:
    if not iso_str or not isinstance(iso_str, str):
        return 0.0
    s = iso_str.strip()
    if not s:
        return 0.0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def format_local_time(iso_str: str) -> str:
    ep = parse_iso_epoch(iso_str)
    if ep <= 0:
        return "N/A"
    return datetime.fromtimestamp(ep, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def format_countdown(reset_iso: str, now_ts: Optional[float] = None) -> str:
    ep = parse_iso_epoch(reset_iso)
    if ep <= 0:
        return "N/A"
    rem = int(round(ep - (now_ts if now_ts is not None else now_epoch())))
    if rem <= 0:
        return "已到重置时间"
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    return f"{m}m {s:02d}s"


def get_data_dir() -> Path:
    env_dir = os.environ.get("QUOTA_GUARD_HOME", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".gemini" / "quota-guard"


def safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def atomic_write_text(path: Path, content: str) -> bool:
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(content, encoding="utf-8")
        for attempt in range(6):
            try:
                os.replace(tmp_path, path)
                return True
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.01 * (attempt + 1))
        return False
    except OSError:
        return False
    finally:
        if safe_is_file(tmp_path):
            try:
                tmp_path.unlink()
            except OSError:
                pass


def atomic_write_json(path: Path, data: Any) -> bool:
    return atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def load_json_file(path: Path, default: Any = None) -> Any:
    if not safe_is_file(path):
        return copy.deepcopy(default)
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return copy.deepcopy(default)


def append_event(data_dir: Path, event: Dict[str, Any]) -> None:
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        payload = {"ts": now_iso(), **event}
        with open(data_dir / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _acquire_os_lock(fd: int, timeout: float) -> bool:
    deadline = time.monotonic() + max(0.1, timeout)
    sleep_sec = 0.005
    while True:
        try:
            if msvcrt is not None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(sleep_sec)
            if sleep_sec < 0.03:
                sleep_sec *= 1.5


def _release_os_lock(fd: int) -> None:
    try:
        if msvcrt is not None:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        elif fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def state_lock(data_dir: Optional[Path] = None, timeout: float = 6.0) -> Iterator[None]:
    root = data_dir or get_data_dir()
    lock_path = root / ".quota_guard.lock"
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    with _PROCESS_RLOCK:
        if _ACTIVE_LOCK_DEPTH.get(key, 0) > 0:
            _ACTIVE_LOCK_DEPTH[key] += 1
            try:
                yield
            finally:
                _ACTIVE_LOCK_DEPTH[key] -= 1
                if _ACTIVE_LOCK_DEPTH[key] <= 0:
                    _ACTIVE_LOCK_DEPTH.pop(key, None)
            return

        fd: Optional[int] = None
        locked = False
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o666)
            locked = _acquire_os_lock(fd, timeout)
        except OSError:
            fd = None

        _ACTIVE_LOCK_DEPTH[key] = 1
        try:
            yield
        finally:
            _ACTIVE_LOCK_DEPTH.pop(key, None)
            if fd is not None:
                if locked:
                    _release_os_lock(fd)
                try:
                    os.close(fd)
                except OSError:
                    pass


def deep_merge_dict(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge_dict(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_config(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    root = data_dir or get_data_dir()
    raw = load_json_file(root / "config.json", default={})
    if not isinstance(raw, dict):
        raw = {}
    return deep_merge_dict(DEFAULT_CONFIG, raw)


def save_config(cfg: Dict[str, Any], data_dir: Optional[Path] = None) -> bool:
    root = data_dir or get_data_dir()
    merged = deep_merge_dict(DEFAULT_CONFIG, cfg)
    return atomic_write_json(root / "config.json", merged)


def load_lease(data_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    root = data_dir or get_data_dir()
    data = load_json_file(root / "lease.json", default=None)
    return data if isinstance(data, dict) else None


def save_lease(lease: Dict[str, Any], data_dir: Optional[Path] = None) -> bool:
    root = data_dir or get_data_dir()
    return atomic_write_json(root / "lease.json", lease)


def load_sessions(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    root = data_dir or get_data_dir()
    data = load_json_file(root / "sessions.json", default={"sessions": {}})
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
        return {"sessions": {}}
    return data


def save_sessions(sessions_doc: Dict[str, Any], data_dir: Optional[Path] = None) -> bool:
    root = data_dir or get_data_dir()
    sessions_doc["updated_at"] = now_iso()
    return atomic_write_json(root / "sessions.json", sessions_doc)


def resolve_agy_bin(config: Optional[Dict[str, Any]] = None) -> str:
    cfg = config or load_config()
    explicit = str(cfg.get("agy_bin") or "").strip()
    if explicit and safe_is_file(Path(explicit).expanduser()):
        return str(Path(explicit).expanduser())

    candidates: List[Path] = []
    if os.name == "nt":
        candidates.extend(
            [
                Path.home() / ".gemini" / "bin" / "agy.exe",
                Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe",
            ]
        )
    else:
        candidates.extend(
            [
                Path.home() / ".gemini" / "bin" / "agy",
                Path.home() / ".local" / "bin" / "agy",
            ]
        )

    for cand in candidates:
        if str(cand) and safe_is_file(cand):
            return str(cand)

    found = shutil.which("agy")
    return found or ""


def resolve_agentapi_bin(config: Optional[Dict[str, Any]] = None) -> str:
    cfg = config or load_config()
    explicit = str(cfg.get("agentapi_bin") or "").strip()
    if explicit and safe_is_file(Path(explicit).expanduser()):
        return str(Path(explicit).expanduser())

    candidates: List[Path] = []
    if os.name == "nt":
        candidates.extend(
            [
                Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi.bat",
                Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi.exe",
            ]
        )
    else:
        candidates.extend(
            [
                Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi",
            ]
        )
    for cand in candidates:
        if safe_is_file(cand):
            return str(cand)

    found = shutil.which("agentapi")
    return found or ""


def resolve_model_group(model_name: str) -> str:
    m = (model_name or "").strip().lower()
    if any(tok in m for tok in ("claude", "sonnet", "opus", "haiku", "gpt", "o1", "o3", "o4", "codex", "3p")):
        return "3p"
    return "gemini"


def parse_agy_usage_json(raw_text: str) -> Dict[str, Any]:
    """Parses stdout of `agy usage --json` into normalized group/bucket records."""
    text = (raw_text or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("No JSON object found in agy usage output")

    payload = json.loads(text[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("agy usage JSON root is not an object")

    status = str(payload.get("status") or "")
    if status and status.upper() != "SUCCESS":
        raise RuntimeError(f"agy usage returned non-SUCCESS status: {status}")

    cmd = payload.get("command") or {}
    data = cmd.get("data") or {}
    groups_raw = data.get("groups") or []
    if not isinstance(groups_raw, list) or not groups_raw:
        raise ValueError("agy usage JSON contains no quota groups")

    buckets_by_id: Dict[str, Dict[str, Any]] = {}
    groups_meta: List[Dict[str, Any]] = []

    for g in groups_raw:
        if not isinstance(g, dict):
            continue
        g_name = str(g.get("name") or "")
        g_desc = str(g.get("description") or "")
        groups_meta.append({"name": g_name, "description": g_desc})
        for b in g.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            bid = str(b.get("id") or "").strip()
            if not bid:
                continue
            frac = b.get("remaining_fraction")
            try:
                frac_f = max(0.0, min(1.0, float(frac)))
            except (TypeError, ValueError):
                frac_f = 1.0
            reset_iso = str(b.get("reset_time") or "").strip()
            buckets_by_id[bid] = {
                "id": bid,
                "group_name": g_name,
                "name": str(b.get("name") or ""),
                "window": str(b.get("window") or ""),
                "remaining_fraction": frac_f,
                "remaining_pct": round(frac_f * 100.0, 2),
                "reset_time": reset_iso,
                "reset_epoch": parse_iso_epoch(reset_iso),
                "description": str(b.get("description") or ""),
            }

    return {
        "status": status or "SUCCESS",
        "buckets": buckets_by_id,
        "groups_meta": groups_meta,
    }


def query_agy_usage(config: Optional[Dict[str, Any]] = None, timeout: float = 20.0) -> Dict[str, Any]:
    agy_bin = resolve_agy_bin(config)
    if not agy_bin:
        raise FileNotFoundError("agy CLI binary not found (checked ~/.gemini/bin/agy.exe and PATH)")
    proc = subprocess.run(
        [agy_bin, "usage", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"agy usage --json failed (exit {proc.returncode}): {err[:400]}")
    return parse_agy_usage_json(proc.stdout)


def compute_group_lease_entry(
    group_key: str,
    group_cfg: Dict[str, Any],
    buckets: Dict[str, Dict[str, Any]],
    prev_entry: Optional[Dict[str, Any]],
    now_ts: float,
) -> Dict[str, Any]:
    b5 = buckets.get(str(group_cfg.get("bucket_5h", ""))) or {}
    bw = buckets.get(str(group_cfg.get("bucket_weekly", ""))) or {}

    pct_5h = float(b5.get("remaining_pct", 100.0))
    pct_wk = float(bw.get("remaining_pct", 100.0))
    reset_5h = str(b5.get("reset_time") or "")
    reset_wk = str(bw.get("reset_time") or "")
    reset_5h_ep = float(b5.get("reset_epoch") or parse_iso_epoch(reset_5h))
    reset_wk_ep = float(bw.get("reset_epoch") or parse_iso_epoch(reset_wk))

    stop_5h = float(group_cfg.get("stop_5h_pct", 10.0))
    hard_5h = float(group_cfg.get("hard_stop_5h_pct", 4.0))
    resume_5h = float(group_cfg.get("resume_5h_pct", 25.0))
    stop_wk = float(group_cfg.get("stop_weekly_pct", 2.0))
    hard_wk = float(group_cfg.get("hard_stop_weekly_pct", 1.0))
    resume_wk = float(group_cfg.get("resume_weekly_pct", 10.0))

    prev_paused = bool(prev_entry and not prev_entry.get("signal_active", True))

    # Determine phase with hysteresis so quotas hovering near stop threshold don't flap
    reason = "ok"
    active_reset_iso = ""
    active_reset_ep = 0.0
    limiting_window = ""

    if pct_wk <= hard_wk:
        state = "HARD_STOP"
        signal_active = False
        reason = "weekly_below_hard_stop"
        limiting_window = "weekly"
        active_reset_iso, active_reset_ep = reset_wk, reset_wk_ep
    elif pct_5h <= hard_5h:
        state = "HARD_STOP"
        signal_active = False
        reason = "5h_below_hard_stop"
        limiting_window = "5h"
        active_reset_iso, active_reset_ep = reset_5h, reset_5h_ep
    elif pct_wk <= stop_wk:
        state = "PAUSED"
        signal_active = False
        reason = "weekly_below_stop"
        limiting_window = "weekly"
        active_reset_iso, active_reset_ep = reset_wk, reset_wk_ep
    elif pct_5h <= stop_5h:
        state = "PAUSED"
        signal_active = False
        reason = "5h_below_stop"
        limiting_window = "5h"
        active_reset_iso, active_reset_ep = reset_5h, reset_5h_ep
    elif prev_paused and (pct_5h < resume_5h or pct_wk < resume_wk):
        # Hysteresis hold until recovery threshold is crossed
        state = "PAUSED"
        signal_active = False
        if pct_wk < resume_wk:
            reason = "weekly_hysteresis_hold"
            limiting_window = "weekly"
            active_reset_iso, active_reset_ep = reset_wk, reset_wk_ep
        else:
            reason = "5h_hysteresis_hold"
            limiting_window = "5h"
            active_reset_iso, active_reset_ep = reset_5h, reset_5h_ep
    else:
        state = "RUNNING"
        signal_active = True
        reason = "ok"

    # Keep the cycle key stable while paused so auto-resume knows which reset wave finished
    prev_cycle_reset = str((prev_entry or {}).get("paused_reset_time") or "")
    paused_reset_time = ""
    if not signal_active:
        paused_reset_time = active_reset_iso or prev_cycle_reset
    else:
        paused_reset_time = ""

    return {
        "group": group_key,
        "label": str(group_cfg.get("label") or group_key),
        "state": state,
        "signal_active": signal_active,
        "reason": reason,
        "limiting_window": limiting_window,
        "five_hour_pct": pct_5h,
        "five_hour_fraction": float(b5.get("remaining_fraction", pct_5h / 100.0)),
        "five_hour_reset_at": reset_5h,
        "five_hour_reset_epoch": reset_5h_ep,
        "five_hour_reset_local": format_local_time(reset_5h),
        "weekly_pct": pct_wk,
        "weekly_fraction": float(bw.get("remaining_fraction", pct_wk / 100.0)),
        "weekly_reset_at": reset_wk,
        "weekly_reset_epoch": reset_wk_ep,
        "weekly_reset_local": format_local_time(reset_wk),
        "active_reset_at": active_reset_iso,
        "active_reset_epoch": active_reset_ep,
        "active_reset_local": format_local_time(active_reset_iso),
        "paused_reset_time": paused_reset_time,
        "evaluated_at": now_iso(now_ts),
    }


def evaluate_signal(
    lease: Optional[Dict[str, Any]],
    config: Dict[str, Any],
    model_name: str = "",
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluates live dead-man's-switch heartbeat & quota signal for a given model."""
    ts = now_ts if now_ts is not None else now_epoch()
    group_key = resolve_model_group(model_name)

    if not config.get("armed", False):
        return {
            "group": group_key,
            "armed": False,
            "signal_active": True,
            "phase": "UNARMED",
            "reason": "guard_disarmed",
            "five_hour_pct": None,
            "weekly_pct": None,
            "active_reset_at": "",
            "active_reset_local": "N/A",
            "lease_age_sec": None,
            "lease_remaining_ttl_sec": None,
        }

    if not isinstance(lease, dict):
        return {
            "group": group_key,
            "armed": True,
            "signal_active": False,
            "phase": "LEASE_MISSING",
            "reason": "lease_missing",
            "five_hour_pct": None,
            "weekly_pct": None,
            "active_reset_at": "",
            "active_reset_local": "N/A",
            "lease_age_sec": None,
            "lease_remaining_ttl_sec": 0.0,
        }

    issued_ep = float(lease.get("issued_at_epoch") or 0.0)
    expires_ep = float(lease.get("expires_at_epoch") or 0.0)
    age_sec = max(0.0, ts - issued_ep) if issued_ep > 0 else 999999.0
    rem_ttl = expires_ep - ts if expires_ep > 0 else -1.0

    groups = lease.get("groups") or {}
    g = groups.get(group_key) or groups.get("gemini") or {}
    pct_5h = g.get("five_hour_pct")
    pct_wk = g.get("weekly_pct")
    reset_at = str(g.get("active_reset_at") or g.get("five_hour_reset_at") or "")
    reset_local = format_local_time(reset_at)

    # Dead-man's-switch check: if watchdog stopped renewing the lease past TTL, signal disappears!
    if expires_ep <= 0 or ts > expires_ep:
        return {
            "group": group_key,
            "armed": True,
            "signal_active": False,
            "phase": "LEASE_EXPIRED",
            "reason": "heartbeat_lease_expired",
            "five_hour_pct": pct_5h,
            "weekly_pct": pct_wk,
            "active_reset_at": reset_at,
            "active_reset_local": reset_local,
            "lease_age_sec": round(age_sec, 1),
            "lease_remaining_ttl_sec": round(rem_ttl, 1),
        }

    g_state = str(g.get("state") or "RUNNING")
    g_active = bool(g.get("signal_active", True))
    g_reason = str(g.get("reason") or "ok")

    if g_active and g_state == "RUNNING":
        phase = "ALLOW"
    elif g_state == "HARD_STOP":
        phase = "HARD_STOP"
    else:
        phase = "DRAIN"

    return {
        "group": group_key,
        "armed": True,
        "signal_active": g_active,
        "phase": phase,
        "reason": g_reason,
        "limiting_window": str(g.get("limiting_window") or ""),
        "five_hour_pct": pct_5h,
        "five_hour_reset_at": str(g.get("five_hour_reset_at") or ""),
        "five_hour_reset_local": format_local_time(str(g.get("five_hour_reset_at") or "")),
        "weekly_pct": pct_wk,
        "weekly_reset_at": str(g.get("weekly_reset_at") or ""),
        "weekly_reset_local": format_local_time(str(g.get("weekly_reset_at") or "")),
        "active_reset_at": reset_at,
        "active_reset_local": reset_local,
        "lease_age_sec": round(age_sec, 1),
        "lease_remaining_ttl_sec": round(rem_ttl, 1),
    }


def read_transcript_active_tokens(transcript_path: str, tail_bytes: int = 262144) -> int:
    """Fast tail-scan of Antigravity transcript.jsonl to read latest active context token count."""
    if not transcript_path:
        return 0
    path = Path(transcript_path)
    if not safe_is_file(path):
        return 0
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            if size > tail_bytes:
                f.seek(size - tail_bytes)
                # Drop partial first line
                f.readline()
            chunk = f.read()
    except OSError:
        return 0

    lines = chunk.decode("utf-8", errors="replace").splitlines()
    for raw_line in reversed(lines):
        line = raw_line.strip()
        if not line or "PLANNER_RESPONSE" not in line:
            continue
        try:
            entry = json.loads(line)
        except Exception:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "PLANNER_RESPONSE":
            continue
        in_tok = int(entry.get("input_tokens", 0) or 0)
        cache_tok = int(entry.get("cache_read_tokens", 0) or 0)
        ctx_tok = in_tok + cache_tok
        if ctx_tok > 0:
            return ctx_tok
    return 0


def query_conversation_parent(cid: str, config: Optional[Dict[str, Any]] = None) -> Tuple[Optional[bool], str]:
    """Returns (is_subagent, parent_conversation_id) via agentapi get-conversation-metadata.

    Returns (None, "") if metadata cannot be queried cleanly.
    """
    if not cid or cid == "unknown":
        return None, ""
    bin_path = resolve_agentapi_bin(config)
    if not bin_path:
        return None, ""
    try:
        proc = subprocess.run(
            [bin_path, "get-conversation-metadata", cid],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
        )
        if proc.returncode != 0:
            return None, ""
        data = json.loads(proc.stdout)
        meta = (
            ((data.get("response") or {}).get("conversationMetadata") or {}).get("metadata")
            or {}
        )
        parent = str(meta.get("parentConversationId") or "").strip()
        nesting = int(meta.get("nestingDepth", 0) or 0)
        return (bool(parent) or nesting > 0), parent
    except Exception:
        return None, ""


def compute_resume_summary_path(session: Dict[str, Any], data_dir: Optional[Path] = None) -> str:
    cid = str(session.get("conversation_id") or "unknown")
    short_id = cid[:8]
    art = str(session.get("artifact_dir") or "").strip()
    if art:
        return str(Path(art) / f"QUOTA_RESUME_SUMMARY_{short_id}.md")
    ws = str(session.get("workspace") or "").strip()
    if ws:
        return str(Path(ws) / ".quota-guard" / f"RESUME_SUMMARY_{short_id}.md")
    root = data_dir or get_data_dir()
    return str(root / "summaries" / f"RESUME_SUMMARY_{short_id}.md")


def is_quota_error_text(text: str) -> bool:
    low = (text or "").lower()
    return any(kw in low for kw in QUOTA_ERROR_KEYWORDS)
