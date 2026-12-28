#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Atomic cross-platform installer for the Antigravity `quota-guard` plugin & scheduled sidecar."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional

EXPECTED_PLUGIN_NAME = "quota-guard"
SIDECAR_ID = "quota-guard-watchdog"

PLUGIN_ITEMS = (
    "plugin.json",
    "hooks.json",
    "README.md",
    "assets",
    "rules",
    "scripts",
    "skills",
)

WINDOWS_TZ_MAP: Dict[str, str] = {
    "China Standard Time": "Asia/Shanghai",
    "Taipei Standard Time": "Asia/Taipei",
    "Tokyo Standard Time": "Asia/Tokyo",
    "Korea Standard Time": "Asia/Seoul",
    "Singapore Standard Time": "Asia/Singapore",
    "India Standard Time": "Asia/Kolkata",
    "UTC": "UTC",
    "GMT Standard Time": "Europe/London",
    "W. Europe Standard Time": "Europe/Berlin",
    "Romance Standard Time": "Europe/Paris",
    "Central Europe Standard Time": "Europe/Prague",
    "Eastern Standard Time": "America/New_York",
    "Central Standard Time": "America/Chicago",
    "Mountain Standard Time": "America/Denver",
    "Pacific Standard Time": "America/Los_Angeles",
    "AUS Eastern Standard Time": "Australia/Sydney",
}


def detect_local_iana_tz() -> str:
    """Best-effort detection of host IANA timezone without external dependencies."""
    tz_env = os.environ.get("TZ", "").strip().lstrip(":")
    if tz_env and ("/" in tz_env or tz_env == "UTC"):
        return tz_env

    if os.name != "nt":
        for candidate in (Path("/etc/timezone"),):
            try:
                if candidate.is_file():
                    val = candidate.read_text(encoding="utf-8").strip()
                    if val and ("/" in val or val == "UTC"):
                        return val
            except OSError:
                pass
        try:
            link = os.path.realpath("/etc/localtime")
            marker = "zoneinfo/"
            idx = link.find(marker)
            if idx != -1:
                zone = link[idx + len(marker) :].strip("/")
                if zone:
                    return zone
        except OSError:
            pass
    else:
        try:
            proc = subprocess.run(
                ["tzutil", "/g"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
            )
            if proc.returncode == 0:
                win_name = proc.stdout.strip()
                if win_name in WINDOWS_TZ_MAP:
                    return WINDOWS_TZ_MAP[win_name]
        except Exception:
            pass

    return "UTC"


def _split_launcher_tokens(cmd_str: str) -> List[str]:
    tokens = shlex.split(cmd_str, posix=(os.name != "nt"))
    if os.name == "nt":
        tokens = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ('"', "'") else t for t in tokens]
    return [t for t in tokens if t]


def _probe_python_launcher(cmd_str: str) -> bool:
    tokens = _split_launcher_tokens(cmd_str)
    if not tokens:
        return False
    exe = tokens[0]
    if not (os.path.isabs(exe) and Path(exe).is_file()) and not shutil.which(exe):
        return False
    probe_cmd = f'{cmd_str} -X utf8 -c "import sys; print(\'QG_PY_OK\' if sys.version_info >= (3, 9) else \'OLD\')"'
    try:
        proc = subprocess.run(probe_cmd, shell=True, capture_output=True, text=True, encoding="utf-8", timeout=5)
        return proc.returncode == 0 and proc.stdout.strip() == "QG_PY_OK"
    except Exception:
        return False


def detect_python_command(preferred: Optional[str] = None) -> str:
    if preferred and preferred.strip():
        if not _probe_python_launcher(preferred.strip()):
            raise RuntimeError(f"Explicit --python-cmd '{preferred}' failed Python 3.9+ check.")
        return preferred.strip()
    defaults = ("python", "py -3", "py", "python3") if os.name == "nt" else ("python3", "python")
    for cand in defaults:
        if _probe_python_launcher(cand):
            return cand
    raise RuntimeError("No working Python 3.9+ launcher found on PATH.")


def rewrite_hooks_command(hooks_path: Path, py_cmd: str) -> None:
    if not hooks_path.is_file():
        return
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    target_cmd = f"{py_cmd} -X utf8 scripts/quota_hook.py"
    lifecycle = data.get("quota-guard-lifecycle", {})
    for key in ("SessionStart", "PreInvocation", "Stop"):
        for item in lifecycle.get(key, []):
            if isinstance(item, dict) and "command" in item:
                item["command"] = target_cmd
    for group in lifecycle.get("PreToolUse", []):
        if isinstance(group, dict):
            for item in group.get("hooks", []):
                if isinstance(item, dict) and "command" in item:
                    item["command"] = target_cmd
    hooks_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def is_verified_plugin_dir(directory: Path) -> bool:
    try:
        if not directory.exists() or not directory.is_dir() or directory.is_symlink():
            return False
        if (directory / ".git").exists():
            return False
        manifest = directory / "plugin.json"
        if not manifest.is_file() or manifest.is_symlink():
            return False
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        return isinstance(meta, dict) and meta.get("name") == EXPECTED_PLUGIN_NAME
    except Exception:
        return False


def _validate_target_path(dst_dir: Path, src_dir: Optional[Path] = None, for_uninstall: bool = False) -> None:
    resolved = dst_dir.resolve(strict=False)
    home = Path.home().resolve(strict=False)
    forbidden = {
        Path(resolved.anchor),
        home,
        home.parent,
        home / ".gemini",
        home / ".gemini" / "config",
        home / ".gemini" / "config" / "plugins",
        Path(tempfile.gettempdir()).resolve(strict=False),
    }
    if resolved in forbidden:
        raise ValueError(f"Refusing dangerous target directory: {dst_dir}")
    if src_dir is not None and src_dir.resolve(strict=False) == resolved:
        raise ValueError("Source and destination directories are identical")
    if dst_dir.exists():
        if for_uninstall and not is_verified_plugin_dir(dst_dir):
            raise ValueError(f"Refusing to uninstall unverified directory: {dst_dir}")
        if not for_uninstall and list(dst_dir.iterdir()) and not is_verified_plugin_dir(dst_dir):
            raise ValueError(f"Refusing to overwrite non-empty foreign directory: {dst_dir}")


def _copy_tree_contents(src_root: Path, dst_root: Path) -> None:
    dst_root.mkdir(parents=True, exist_ok=True)
    staged_rels = set()
    for src_file in src_root.rglob("*"):
        if src_file.is_dir():
            continue
        rel = src_file.relative_to(src_root)
        staged_rels.add(rel)
        dst_file = dst_root / rel
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = dst_file.with_name(f".{dst_file.name}.tmp.{os.getpid()}.{time.time_ns()}")
        try:
            shutil.copy2(src_file, tmp_file)
            os.replace(tmp_file, dst_file)
        finally:
            if tmp_file.exists():
                try:
                    tmp_file.unlink()
                except OSError:
                    pass
    for existing_file in list(dst_root.rglob("*")):
        if existing_file.is_dir():
            continue
        if existing_file.relative_to(dst_root) not in staged_rels:
            try:
                existing_file.unlink()
            except OSError:
                pass


def _swap_staged_dir(stage_dir: Path, dst_dir: Path, backup_dir: Path) -> None:
    if not dst_dir.exists():
        os.replace(stage_dir, dst_dir)
        return
    try:
        os.replace(dst_dir, backup_dir)
    except PermissionError:
        shutil.copytree(dst_dir, backup_dir)
        try:
            _copy_tree_contents(stage_dir, dst_dir)
        except Exception:
            _copy_tree_contents(backup_dir, dst_dir)
            raise
        finally:
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
        return
    try:
        os.replace(stage_dir, dst_dir)
    except Exception:
        if backup_dir.exists() and not dst_dir.exists():
            os.replace(backup_dir, dst_dir)
        raise
    finally:
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)


def write_sidecar_config(
    plugin_dst_dir: Path,
    sidecar_dir: Path,
    cron_tz: str = "",
    cron_expr: str = "*/2 * * * *",
) -> Path:
    """Writes Antigravity Scheduled Automation sidecar.json (starts DISABLED by user policy)."""
    zone = (cron_tz or "").strip() or detect_local_iana_tz()
    py_exe = str(Path(sys.executable).resolve())
    watchdog_abs = str((plugin_dst_dir / "scripts" / "quota_watchdog.py").resolve())
    sidecar_obj = {
        "builtin": "schedule",
        "args": [
            f"CRON_TZ={zone} {cron_expr}",
            py_exe,
            "-X",
            "utf8",
            watchdog_abs,
            "--sidecar-tick",
        ],
        "restart_policy": "always",
        "display_name": "Quota Guard Watchdog",
        "description": (
            f"Every 2 minutes ({zone}), checks real 5h/weekly Antigravity quotas via agy CLI "
            "with smart reset-time backoff, renews the heartbeat lease, and automatically resumes "
            "paused root conversations (with /compact when active context >= 150k tokens) once quota recovers."
        ),
    }
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    out_file = sidecar_dir / "sidecar.json"
    out_file.write_text(json.dumps(sidecar_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_file


def uninstall(dst_dir: Path, sidecar_dir: Optional[Path] = None) -> int:
    """Safely removes a verified quota-guard plugin install and its scheduled sidecar."""
    if dst_dir.exists():
        _validate_target_path(dst_dir, for_uninstall=True)
        shutil.rmtree(dst_dir)
        print(f"[quota-guard] Removed plugin -> {dst_dir}")
    else:
        print(f"[quota-guard] Plugin directory not found (already removed): {dst_dir}")

    if sidecar_dir is not None and sidecar_dir.exists():
        sc_json = sidecar_dir / "sidecar.json"
        if sc_json.is_file() and sidecar_dir.name == SIDECAR_ID:
            shutil.rmtree(sidecar_dir)
            print(f"[quota-guard] Removed scheduled sidecar -> {sidecar_dir}")
    return 0


def install(
    src_dir: Path,
    dst_dir: Path,
    sidecar_dir: Optional[Path] = None,
    python_cmd: Optional[str] = None,
    cron_tz: str = "",
    run_doctor: bool = True,
) -> int:
    if not (src_dir / "plugin.json").is_file():
        raise FileNotFoundError(f"Missing plugin.json in {src_dir}")
    _validate_target_path(dst_dir, src_dir=src_dir, for_uninstall=False)
    py_cmd = detect_python_command(preferred=python_cmd)

    dst_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = dst_dir.parent / f".{dst_dir.name}.stage.{os.getpid()}.{time.time_ns()}"
    backup_dir = dst_dir.parent / f".{dst_dir.name}.backup.{os.getpid()}.{time.time_ns()}"
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".tmp.*", ".DS_Store")

    try:
        stage_dir.mkdir(parents=True, exist_ok=False)
        for name in PLUGIN_ITEMS:
            src_item = src_dir / name
            if not src_item.exists():
                continue
            dst_item = stage_dir / name
            if src_item.is_dir():
                shutil.copytree(src_item, dst_item, ignore=ignore)
            else:
                shutil.copy2(src_item, dst_item)

        rewrite_hooks_command(stage_dir / "hooks.json", py_cmd)

        if run_doctor:
            ctl = stage_dir / "scripts" / "quota_ctl.py"
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(ctl), "doctor", "--offline"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            if proc.returncode != 0:
                print(proc.stdout, file=sys.stderr)
                print(proc.stderr, file=sys.stderr)
                raise RuntimeError("quota-guard offline doctor failed in staging; existing install untouched")

        _swap_staged_dir(stage_dir, dst_dir, backup_dir)
        print(f"[quota-guard] Installed plugin -> {dst_dir} (hook launcher: '{py_cmd} -X utf8')")

        if sidecar_dir is not None:
            sc_path = write_sidecar_config(dst_dir, sidecar_dir, cron_tz=cron_tz)
            print(f"[quota-guard] Wrote scheduled automation sidecar (DISABLED by default) -> {sc_path}")
        return 0
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Install AGY-QuotaGuard plugin and scheduled automation sidecar")
    parser.add_argument(
        "--dest",
        default=str(Path.home() / ".gemini" / "config" / "plugins" / EXPECTED_PLUGIN_NAME),
    )
    parser.add_argument(
        "--sidecar-dir",
        default=str(Path.home() / ".gemini" / "config" / "sidecars" / SIDECAR_ID),
    )
    parser.add_argument("--no-sidecar", action="store_true")
    parser.add_argument("--uninstall", action="store_true", help="Remove verified plugin and scheduled sidecar")
    parser.add_argument("--python-cmd", default="")
    parser.add_argument("--cron-tz", default="", help="IANA timezone for CRON_TZ (default: auto-detect or UTC)")
    parser.add_argument("--no-doctor", action="store_true")
    args = parser.parse_args()

    here = Path(__file__).resolve().parent
    src = here.parent if (here.parent / "plugin.json").is_file() else here
    dst = Path(args.dest).expanduser()
    sc = None if args.no_sidecar else Path(args.sidecar_dir).expanduser()
    if args.uninstall:
        return uninstall(dst_dir=dst, sidecar_dir=sc)
    return install(
        src_dir=src,
        dst_dir=dst,
        sidecar_dir=sc,
        python_cmd=args.python_cmd or None,
        cron_tz=args.cron_tz,
        run_doctor=not args.no_doctor,
    )


if __name__ == "__main__":
    raise SystemExit(main())
