#!/usr/bin/env python3
"""Video Prompt Manager 用の軽量ローカル起動サーバー（Python 標準ライブラリのみ）。

- `127.0.0.1` のみバインドし、外部ネットワークへは公開しません。
- `video_prompt_saver.html` の配信、バッチ JSON 保存、`--dry-run` 検証、
  対話型 PowerShell ウィンドウでの本番起動、および `logs/batch_*.json` 閲覧を提供します。
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
import urllib.request
import webbrowser

BASE_DIR = Path(__file__).resolve().parent
HTML_PATH = BASE_DIR / "video_prompt_saver.html"
LOCAL_CONFIG_PATH = BASE_DIR / "local_config.json"
DEFAULT_QUEUE_PATH = BASE_DIR / "data" / "queue.json"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_VM_PROFILES_RE = re.compile(r"^[A-Za-z0-9_:, -]{0,80}$")

DEFAULT_QUEUE_SETTINGS: dict[str, Any] = {
    "auto_dispatch": True,
    "paused": False,
    "max_queue_items": 50,
    "on_failure": "continue",
    "poll_interval_sec": 10,
    "default_vm_profiles": "",
    "default_storage_mode": "drive",
    "default_retry_forever": False,
    "default_vm_retry_interval_sec": 300,
    "default_output_dir": "",
}

_ACTIVE_QUEUE_STATUSES = frozenset({"waiting_connection", "running"})
_WAITING_PHASES = frozenset({"starting", "initialized", "preflight_checked", "vm_provisioning"})

logger = logging.getLogger("video_prompt_saver.server")


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )


def _is_valid_runner_dir(candidate: Path) -> bool:
    return candidate.is_dir() and (candidate / "scripts" / "run_batch.py").is_file()


def load_default_runner_dir(*, config_path: Path = LOCAL_CONFIG_PATH, base_dir: Path = BASE_DIR) -> str:
    """環境変数 `CCR_RUNNER_DIR`・`local_config.json`・clone位置基準の動的探索から既定 runner パスを返す。"""
    env_val = os.environ.get("CCR_RUNNER_DIR", "").strip()
    if env_val:
        return env_val
    if config_path.is_file():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw = data.get("runner_dir")
                if isinstance(raw, str) and raw.strip():
                    return raw.strip()
        except (OSError, json.JSONDecodeError):
            logger.warning("local_config.json の読み込みに失敗しました: %s", config_path)
    candidates = (
        base_dir.parent,
        Path.cwd(),
        base_dir,
        base_dir.parent / "colab-cli-comfyui-runner",
        base_dir.parent.parent / "colab-cli-comfyui-runner",
        base_dir.parent.parent / "python" / "colab-cli-comfyui-runner",
    )
    for cand in candidates:
        resolved = cand.resolve()
        if _is_valid_runner_dir(resolved):
            return str(resolved)
    return ""


def _validate_runner_dir(raw_path: str) -> Path:
    effective = raw_path.strip() if raw_path else ""
    if not effective:
        effective = load_default_runner_dir()
    if not effective:
        raise ValueError("runner_dir を指定してください（または local_config.json / CCR_RUNNER_DIR を設定）。")
    runner_dir = Path(effective).expanduser().resolve()
    if not runner_dir.is_dir():
        raise ValueError(f"colab-cli-comfyui-runner ディレクトリが存在しません: {runner_dir}")
    run_batch_py = runner_dir / "scripts" / "run_batch.py"
    if not run_batch_py.is_file():
        raise ValueError(f"scripts/run_batch.py が見つかりません: {runner_dir}")
    return runner_dir


def _validate_batch_dict(batch_obj: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(batch_obj, dict):
        raise ValueError("batch は JSON オブジェクトで指定してください。")
    if batch_obj.get("schema_version") != "1.0":
        raise ValueError("batch.schema_version は '1.0' である必要があります。")
    batch_id = batch_obj.get("batch_id")
    if not isinstance(batch_id, str) or not _ID_RE.match(batch_id):
        raise ValueError("batch.batch_id は 1〜64 文字の英数字・_・- で指定してください。")
    jobs = batch_obj.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("batch.jobs は 1 件以上の配列である必要があります。")
    return batch_id, batch_obj


def save_batch_json(runner_dir: Path, batch_obj: Any) -> tuple[str, Path]:
    """検証済み BatchSpec JSON を `<runner_dir>/tmp_script/<batch_id>.json` へ保存する。"""
    batch_id, validated = _validate_batch_dict(batch_obj)
    out_dir = (runner_dir / "tmp_script").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    target = (out_dir / f"{batch_id}.json").resolve()
    if target.parent != out_dir:
        raise ValueError("不正な出力パスが指定されました。")
    target.write_text(json.dumps(validated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return batch_id, target


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def build_launch_ps1(
    runner_dir: Path,
    batch_path: Path,
    *,
    vm_profiles: str = "",
    storage_mode: str = "drive",
    retry_forever: bool = False,
    vm_retry_interval_sec: int = 300,
    output_dir: str = "",
) -> str:
    """対話型 PowerShell ウィンドウで `scripts/run_batch.py` を起動するスクリプト本文を生成する。"""
    cleaned_vm = vm_profiles.strip()
    if cleaned_vm and not _VM_PROFILES_RE.match(cleaned_vm):
        raise ValueError(f"vm_profiles に許可されていない文字が含まれています: {cleaned_vm!r}")
    cleaned_mode = (storage_mode or "drive").strip().lower()
    if cleaned_mode not in {"drive", "hf"}:
        raise ValueError(f"storage_mode は 'drive' または 'hf' を指定してください: {storage_mode!r}")
    if retry_forever and (isinstance(vm_retry_interval_sec, bool) or int(vm_retry_interval_sec) < 10):
        raise ValueError("vm_retry_interval_sec は 10 秒以上で指定してください。")
    cleaned_out = output_dir.strip().strip('"').strip("'").strip()

    rel_batch = batch_path.resolve().relative_to(runner_dir.resolve()).as_posix()
    lines = [
        "$ErrorActionPreference = 'Continue'",
        f"$RepoRoot = {_ps_quote(str(runner_dir.resolve()))}",
        f"$BatchPath = {_ps_quote(rel_batch)}",
        f"$StorageMode = {_ps_quote(cleaned_mode)}",
        "Write-Host '=== Video Prompt Manager: Colab Batch Launch ===' -ForegroundColor Cyan",
        'Write-Host "Repo : $RepoRoot"',
        'Write-Host "Batch: $BatchPath"',
        'Write-Host "Mode : $StorageMode"',
    ]
    cmd_parts = [
        "uv --directory $RepoRoot run --no-sync python scripts/run_batch.py",
        "--batch $BatchPath",
        "--storage-mode $StorageMode",
    ]
    if cleaned_vm:
        lines.append(f"$VmProfiles = {_ps_quote(cleaned_vm)}")
        lines.append('Write-Host "GPUs : $VmProfiles"')
        cmd_parts.append("--vm-profiles $VmProfiles")
    if retry_forever:
        interval = int(vm_retry_interval_sec)
        lines.append(f'Write-Host "Retry: infinite (interval {interval}s, Ctrl+C to stop)"')
        cmd_parts.append(f"--retry-forever --vm-retry-interval-sec {interval}")
    if cleaned_mode == "hf" and cleaned_out:
        lines.append(f"$OutputDir = {_ps_quote(cleaned_out)}")
        lines.append('Write-Host "Out  : $OutputDir"')
        cmd_parts.append("--output-dir $OutputDir")
    lines.append(" ".join(cmd_parts))
    lines.append("Write-Host ''")
    lines.append("Write-Host '=== 終了しました。何かキーを押すとウィンドウを閉じます ===' -ForegroundColor Yellow")
    lines.append("$null = $Host.UI.RawUI.ReadKey('NoEcho,IncludeKeyDown')")
    return "\n".join(lines) + "\n"


def list_execution_logs(runner_dir: Path, *, limit: int = 10) -> list[dict[str, Any]]:
    """`<runner_dir>/logs/batch_*.json` を更新日時降順で読み込んでサマリ配列を返す。"""
    logs_dir = runner_dir / "logs"
    if not logs_dir.is_dir():
        return []
    files = sorted(
        (p for p in logs_dir.glob("batch_*.json") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    results: list[dict[str, Any]] = []
    for path in files[: max(1, min(limit, 50))]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        jobs = raw.get("jobs") if isinstance(raw.get("jobs"), list) else []
        succeeded = sum(1 for j in jobs if isinstance(j, dict) and j.get("status") == "succeeded")
        failed = sum(1 for j in jobs if isinstance(j, dict) and j.get("status") == "failed")
        skipped = sum(1 for j in jobs if isinstance(j, dict) and j.get("status") == "skipped")
        cu_before = raw.get("cu_before")
        cu_after = raw.get("cu_after")
        cu_consumed: float | None = None
        if isinstance(cu_before, (int, float)) and isinstance(cu_after, (int, float)):
            cu_consumed = round(float(cu_before) - float(cu_after), 2)
        results.append(
            {
                "filename": path.name,
                "execution_id": raw.get("execution_id"),
                "batch_id": raw.get("batch_id"),
                "status": raw.get("status"),
                "started_at": raw.get("started_at"),
                "ended_at": raw.get("ended_at"),
                "updated_at": datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
                .astimezone()
                .isoformat(timespec="seconds"),
                "cu_before": cu_before,
                "cu_after": cu_after,
                "cu_consumed": cu_consumed,
                "succeeded_count": succeeded,
                "failed_count": failed,
                "skipped_count": skipped,
                "job_count": len(jobs),
                "jobs": [
                    {
                        "job_id": j.get("job_id"),
                        "status": j.get("status"),
                        "elapsed_sec": j.get("elapsed_sec"),
                        "output_relpath": j.get("output_relpath"),
                        "error_code": j.get("error_code"),
                    }
                    for j in jobs
                    if isinstance(j, dict)
                ],
            }
        )
    return results


_ACTIVE_BATCH_STATUSES = frozenset(
    {"initialized", "preflight_checked", "vm_provisioning", "env_restoring", "running", "stopping"}
)


def is_pid_alive(pid: int) -> bool:
    """ローカルOS上で指定PIDのプロセスが生存しているかを判定する。"""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        process_query_limited_info = 0x1000
        still_active = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(process_query_limited_info, False, pid)
        if not handle:
            # ERROR_ACCESS_DENIED (5) means process exists but access is restricted.
            return ctypes.get_last_error() == 5
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == still_active
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def check_active_colab_sessions() -> list[str] | None:
    """`colab sessions` を実行し、残存セッション名一覧を返す（失敗時は None）。"""
    colab_bin = shutil.which("colab")
    if not colab_bin:
        return None
    try:
        proc = subprocess.run(
            [colab_bin, "sessions"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if "No active sessions found" in out:
        return []
    if proc.returncode != 0:
        return None
    return re.findall(r"\bccr-[A-Za-z0-9-]+\b", out)


def detect_active_colab_command() -> str | None:
    """実行中の `colab` サブコマンド文字列を高速に取得する（Windows 用、失敗時は None）。"""
    if sys.platform != "win32":
        return None
    try:
        proc = subprocess.run(
            [
                _resolve_powershell_exe(),
                "-NoProfile",
                "-Command",
                (
                    "Get-CimInstance Win32_Process -Filter \"Name='colab.exe'\" "
                    "| Select-Object -First 1 -ExpandProperty CommandLine"
                ),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            check=False,
        )
        cmd = proc.stdout.strip()
        return cmd if cmd else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def get_live_status(
    runner_dir: Path,
    *,
    active_command_getter: Any = detect_active_colab_command,
    pid_alive_checker: Any = is_pid_alive,
) -> dict[str, Any]:
    """`state/active_batch.lock` のPID生存確認・最新 `logs/batch_*.json`・実行中 `colab` から現在状態を返す。"""
    lock_path = runner_dir / "state" / "active_batch.lock"
    has_lock = lock_path.is_file()
    lock_info: dict[str, Any] | None = None
    if has_lock:
        try:
            loaded_lock = json.loads(lock_path.read_text(encoding="utf-8"))
            if isinstance(loaded_lock, dict):
                lock_info = loaded_lock
        except (OSError, json.JSONDecodeError):
            lock_info = None

    raw_pid = lock_info.get("pid") if lock_info else None
    lock_pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0 else None
    lock_pid_alive: bool | None = bool(pid_alive_checker(lock_pid)) if (has_lock and lock_pid is not None) else None

    latest_logs = list_execution_logs(runner_dir, limit=1)
    latest = latest_logs[0] if latest_logs else None
    latest_status = str(latest.get("status") or "") if latest else ""
    is_log_active = latest_status in _ACTIVE_BATCH_STATUSES

    live_status_path = runner_dir / "state" / "live_status.json"
    live_info: dict[str, Any] | None = None
    if live_status_path.is_file():
        try:
            loaded_live = json.loads(live_status_path.read_text(encoding="utf-8"))
            if isinstance(loaded_live, dict):
                live_info = loaded_live
        except (OSError, json.JSONDecodeError):
            live_info = None

    # PID生存が確認できて live_status.json がある場合は重い Get-CimInstance をスキップ
    skip_cim = has_lock and lock_pid_alive is True and live_info is not None
    active_command = None if skip_cim else (active_command_getter() if (has_lock or is_log_active) else None)

    has_stale_lock = False
    block_reason = ""
    batch_id = (latest.get("batch_id") if latest else None) or (lock_info.get("batch_id") if lock_info else None)

    if has_lock and lock_pid_alive is True:
        state = "running"
        block_reason = f"バッチ {batch_id or '(不明)'} (PID={lock_pid}) が実行中のため多重起動できません。"
    elif has_lock and active_command:
        state = "running" if lock_pid is None else "external_running"
        has_stale_lock = lock_pid_alive is False
        block_reason = "colab.exe プロセスが実行中のため多重起動できません。"
    elif has_lock and (lock_pid_alive is False or (lock_pid is None and not is_log_active)):
        state = "stale_lock"
        has_stale_lock = True
        pid_note = f"PID={lock_pid} 終了済み" if lock_pid is not None else "PID情報なし"
        block_reason = (
            f"前回の残存ロックがあります ({batch_id or '(不明)'} / {pid_note})。"
            "「残存ロックを解除」してから再実行してください。"
        )
    elif has_lock:
        state = "running"
        block_reason = f"バッチ {batch_id or '(不明)'} のロックが有効なため多重起動できません。"
    elif active_command:
        state = "external_running"
        block_reason = "外部で colab.exe が実行中のため多重起動できません。"
    elif latest_status in {"completed", "aborted"}:
        state = latest_status
    else:
        state = "idle"

    is_running = state in {"running", "external_running"}
    can_launch = state in {"idle", "completed", "aborted"}

    phase = latest_status if latest else ("starting" if has_lock else "idle")
    if state == "stale_lock":
        phase = "stale_lock"
    elif state == "external_running":
        phase = "external_running"
    elif not is_running and latest_status in {"completed", "aborted"}:
        phase = latest_status
    elif not is_running:
        phase = "idle"

    started_at = (latest.get("started_at") if latest else None) or (lock_info.get("acquired_at") if lock_info else None)
    elapsed_sec: int | None = None
    if started_at:
        try:
            started_dt = datetime.fromisoformat(str(started_at))
            if started_dt.tzinfo is None:
                started_dt = started_dt.replace(tzinfo=timezone.utc)
            end_ref = (
                datetime.now(timezone.utc)
                if is_running
                else datetime.fromisoformat(str(latest["ended_at"]))
                if latest and latest.get("ended_at")
                else None
            )
            if end_ref is not None:
                if end_ref.tzinfo is None:
                    end_ref = end_ref.replace(tzinfo=timezone.utc)
                elapsed_sec = max(0, int((end_ref - started_dt).total_seconds()))
        except ValueError:
            elapsed_sec = None

    return {
        "state": state,
        "is_running": is_running,
        "can_launch": can_launch,
        "block_reason": block_reason,
        "has_lock": has_lock,
        "has_stale_lock": has_stale_lock,
        "lock_pid": lock_pid,
        "lock_pid_alive": lock_pid_alive,
        "phase": phase,
        "batch_id": batch_id,
        "session_name": lock_info.get("session_name") if lock_info else None,
        "started_at": started_at,
        "ended_at": latest.get("ended_at") if latest else None,
        "last_log_updated_at": latest.get("updated_at") if latest else None,
        "elapsed_sec": elapsed_sec,
        "cu_before": latest.get("cu_before") if latest else None,
        "cu_after": latest.get("cu_after") if latest else None,
        "cu_consumed": latest.get("cu_consumed") if latest else None,
        "succeeded_count": latest.get("succeeded_count", 0) if latest else 0,
        "failed_count": latest.get("failed_count", 0) if latest else 0,
        "skipped_count": latest.get("skipped_count", 0) if latest else 0,
        "job_count": latest.get("job_count", 0) if latest else 0,
        "trying_gpu": live_info.get("trying_gpu") if live_info else None,
        "connected_gpu": live_info.get("connected_gpu") if live_info else None,
        "round": live_info.get("round") if live_info else None,
        "next_retry_at": live_info.get("next_retry_at") if live_info else None,
        "current_job": live_info.get("current_job") if live_info else None,
        "last_message": live_info.get("last_message") if live_info else None,
        "last_error": live_info.get("last_error") if live_info else None,
        "live_updated_at": live_info.get("updated_at") if live_info else None,
        "active_command": active_command,
    }


def clear_stale_lock(
    runner_dir: Path,
    *,
    active_command_getter: Any = detect_active_colab_command,
    pid_alive_checker: Any = is_pid_alive,
    sessions_checker: Any = check_active_colab_sessions,
) -> dict[str, Any]:
    """PID終了済みかつアクティブColabセッションなしを確認できた場合のみ `active_batch.lock` を削除する。"""
    lock_path = runner_dir / "state" / "active_batch.lock"
    if not lock_path.is_file():
        return {"ok": True, "cleared": False, "message": "残存ロックはありません。"}

    st = get_live_status(
        runner_dir,
        active_command_getter=active_command_getter,
        pid_alive_checker=pid_alive_checker,
    )
    if st["is_running"]:
        raise RuntimeError(st["block_reason"] or "実行中のプロセスがあるためロックを解除できません。")
    if not st["has_stale_lock"]:
        raise RuntimeError("ロックの安全確認ができないため解除できません。")

    sessions = sessions_checker()
    session_name = st.get("session_name")
    if sessions:
        if session_name and session_name in sessions:
            raise RuntimeError(
                f"Colab サーバー上にセッション '{session_name}' が残存しています。"
                f"先に `colab stop -s {session_name}` で停止してください。"
            )
        raise RuntimeError(
            f"Colab サーバー上にアクティブなセッション ({', '.join(sessions)}) が残存しています。"
            "ブラウザまたは `colab sessions` で確認してください。"
        )

    lock_path.unlink()
    return {
        "ok": True,
        "cleared": True,
        "cleared_batch_id": st.get("batch_id"),
        "cleared_pid": st.get("lock_pid"),
        "cleared_session_name": session_name,
        "message": "残存ロックを解除しました。",
    }


def build_launch_popen_kwargs(*, platform: str | None = None) -> dict[str, Any]:
    """対話型コンソールでバッチを起動するための `subprocess.Popen` 引数を返す。

    Windows では `CREATE_NEW_CONSOLE` と同時に `stdin=DEVNULL` を渡すと、
    新規コンソール配下の `colab drivemount` の `sys.stdin` が NUL となり
    Enter 待ちが即時 EOF で素通りする（HTTP 400 連続失敗）ため、標準入出力は指定しない。
    """
    target_platform = sys.platform if platform is None else platform
    if target_platform == "win32":
        return {"creationflags": int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010))}
    return {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }


def _resolve_powershell_exe() -> str:
    return shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"


def _resolve_uv_exe() -> str:
    return shutil.which("uv") or "uv"


def _is_allowed_origin(origin: str | None) -> str | None:
    if not origin:
        return None
    if origin == "null":
        return "null"
    parsed = urlparse(origin)
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}:
        return origin
    return None


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _validate_queue_settings_patch(patch: Any, current: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise ValueError("settings は JSON オブジェクトで指定してください。")
    updated = dict(current)
    if "auto_dispatch" in patch:
        updated["auto_dispatch"] = bool(patch["auto_dispatch"])
    if "paused" in patch:
        updated["paused"] = bool(patch["paused"])
    if "max_queue_items" in patch:
        val = patch["max_queue_items"]
        if isinstance(val, bool) or not isinstance(val, int) or not (1 <= val <= 500):
            raise ValueError("max_queue_items は 1〜500 の整数で指定してください。")
        updated["max_queue_items"] = val
    if "on_failure" in patch:
        val = str(patch["on_failure"]).strip().lower()
        if val not in {"continue", "pause"}:
            raise ValueError("on_failure は 'continue' または 'pause' を指定してください。")
        updated["on_failure"] = val
    if "poll_interval_sec" in patch:
        val = patch["poll_interval_sec"]
        if isinstance(val, bool) or not isinstance(val, int) or not (3 <= val <= 120):
            raise ValueError("poll_interval_sec は 3〜120 の整数で指定してください。")
        updated["poll_interval_sec"] = val
    if "default_vm_profiles" in patch:
        val = str(patch["default_vm_profiles"] or "").strip()
        if val and not _VM_PROFILES_RE.match(val):
            raise ValueError(f"default_vm_profiles に許可されていない文字が含まれています: {val!r}")
        updated["default_vm_profiles"] = val
    if "default_storage_mode" in patch:
        val = str(patch["default_storage_mode"] or "drive").strip().lower()
        if val not in {"drive", "hf"}:
            raise ValueError("default_storage_mode は 'drive' または 'hf' を指定してください。")
        updated["default_storage_mode"] = val
    if "default_retry_forever" in patch:
        updated["default_retry_forever"] = bool(patch["default_retry_forever"])
    if "default_vm_retry_interval_sec" in patch:
        val = patch["default_vm_retry_interval_sec"]
        if isinstance(val, bool) or not isinstance(val, int) or not (10 <= val <= 1800):
            raise ValueError("default_vm_retry_interval_sec は 10〜1800 の整数で指定してください。")
        updated["default_vm_retry_interval_sec"] = val
    if "default_output_dir" in patch:
        updated["default_output_dir"] = str(patch["default_output_dir"] or "").strip().strip('"').strip("'").strip()
    return updated


class QueueManager:
    """ComfyUIライクな永続キューおよび直列ディスパッチャ。"""

    def __init__(
        self,
        queue_path: Path = DEFAULT_QUEUE_PATH,
        *,
        status_getter: Any = get_live_status,
        logs_getter: Any = list_execution_logs,
        launcher: Any = None,
    ) -> None:
        self._path = queue_path
        self._lock = threading.RLock()
        self._status_getter = status_getter
        self._logs_getter = logs_getter
        self._launcher = launcher or self._default_launcher
        self._settings: dict[str, Any] = dict(DEFAULT_QUEUE_SETTINGS)
        self._items: list[dict[str, Any]] = []
        self._seq = 1
        self._load()

    def _load(self) -> None:
        with self._lock:
            if not self._path.is_file():
                return
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                logger.warning("queue.json の読み込みに失敗したため既定状態で初期化します: %s", self._path)
                return
            if not isinstance(raw, dict):
                return
            raw_settings = raw.get("settings")
            if isinstance(raw_settings, dict):
                merged = dict(DEFAULT_QUEUE_SETTINGS)
                try:
                    merged = _validate_queue_settings_patch(raw_settings, merged)
                except ValueError:
                    merged = dict(DEFAULT_QUEUE_SETTINGS)
                self._settings = merged
            raw_items = raw.get("items")
            if isinstance(raw_items, list):
                self._items = [i for i in raw_items if isinstance(i, dict) and isinstance(i.get("id"), str)]
            raw_seq = raw.get("seq")
            if isinstance(raw_seq, int) and raw_seq >= 1:
                self._seq = raw_seq

    def _save(self) -> None:
        _atomic_write_json(
            self._path,
            {
                "schema_version": "1.0",
                "updated_at": _now_iso(),
                "seq": self._seq,
                "settings": self._settings,
                "items": self._items,
            },
        )

    @staticmethod
    def _default_launcher(
        runner_dir: Path,
        batch_path: Path,
        *,
        vm_profiles: str,
        storage_mode: str,
        retry_forever: bool,
        vm_retry_interval_sec: int,
        output_dir: str,
    ) -> Path:
        ps1_content = build_launch_ps1(
            runner_dir,
            batch_path,
            vm_profiles=vm_profiles,
            storage_mode=storage_mode,
            retry_forever=retry_forever,
            vm_retry_interval_sec=vm_retry_interval_sec,
            output_dir=output_dir,
        )
        ps1_path = batch_path.with_suffix(".launch.ps1")
        ps1_path.write_text(ps1_content, encoding="utf-8-sig")
        pwsh_bin = _resolve_powershell_exe()
        popen_kwargs = build_launch_popen_kwargs()
        subprocess.Popen(
            [pwsh_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1_path)],
            **popen_kwargs,
        )
        return ps1_path

    def get_snapshot(
        self,
        runner_dir: Path | None = None,
        *,
        include_external: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            display_items: list[dict[str, Any]] = [dict(i) for i in self._items]

            target_runner = runner_dir
            if include_external and target_runner is None:
                default_raw = load_default_runner_dir()
                if default_raw:
                    cand = Path(default_raw).expanduser().resolve()
                    if _is_valid_runner_dir(cand):
                        target_runner = cand

            if include_external and target_runner is not None and target_runner.is_dir():
                st_live = self._status_getter(target_runner)
                if st_live.get("is_running") or st_live.get("state") == "stale_lock":
                    ext_batch_id = str(st_live.get("batch_id") or "")
                    already_tracked = any(
                        i.get("batch_id") == ext_batch_id and i.get("status") in _ACTIVE_QUEUE_STATUSES
                        for i in display_items
                        if ext_batch_id
                    )
                    if not already_tracked:
                        phase = str(st_live.get("phase") or "")
                        if st_live.get("state") == "stale_lock":
                            synth_status = "failed"
                            synth_note = str(st_live.get("block_reason") or "残存ロック検知")
                        elif phase in _WAITING_PHASES:
                            synth_status = "waiting_connection"
                            synth_note = str(
                                st_live.get("last_message") or "Colab VM 接続・確保待ち（キュー外 / 起動済み）"
                            )
                        else:
                            synth_status = "running"
                            synth_note = str(
                                st_live.get("last_message") or f"実行中 ({phase or 'running'})（キュー外 / 起動済み）"
                            )
                        synth_item: dict[str, Any] = {
                            "id": f"ext-{ext_batch_id or 'active'}",
                            "batch_id": ext_batch_id or "(実行中)",
                            "batch_path": "",
                            "runner_dir": str(target_runner.resolve()),
                            "model_name": "",
                            "job_count": int(st_live.get("job_count") or 0),
                            "status": synth_status,
                            "vm_profiles": "",
                            "storage_mode": "",
                            "retry_forever": False,
                            "vm_retry_interval_sec": 0,
                            "output_dir": "",
                            "created_at": st_live.get("started_at") or _now_iso(),
                            "started_at": st_live.get("started_at"),
                            "ended_at": None,
                            "launcher_path": None,
                            "external": True,
                            "note": synth_note,
                        }
                        display_items.insert(0, synth_item)

            counts = {
                "queued": 0,
                "waiting_connection": 0,
                "running": 0,
                "completed": 0,
                "failed": 0,
                "cancelled": 0,
            }
            active_item_id: str | None = None
            for item in display_items:
                st = str(item.get("status") or "queued")
                if st in counts:
                    counts[st] += 1
                if st in _ACTIVE_QUEUE_STATUSES and active_item_id is None:
                    active_item_id = str(item.get("id"))
            return {
                "settings": dict(self._settings),
                "paused": bool(self._settings.get("paused", False)),
                "counts": counts,
                "active_item_id": active_item_id,
                "items": display_items,
            }

    def record_external_launch(
        self,
        runner_dir: Path,
        batch_id: str,
        batch_path: Path,
        batch_obj: Any,
        *,
        vm_profiles: str = "",
        storage_mode: str = "drive",
        retry_forever: bool = False,
        vm_retry_interval_sec: int = 300,
        output_dir: str = "",
        launcher_path: Path | None = None,
    ) -> dict[str, Any]:
        """単発起動 (`/api/batch/launch`) したバッチもキュー一覧へ反映する。"""
        with self._lock:
            item_id = f"q-{self._seq:04d}"
            self._seq += 1
            jobs = batch_obj.get("jobs") if isinstance(batch_obj, dict) else []
            item: dict[str, Any] = {
                "id": item_id,
                "batch_id": batch_id,
                "batch_path": str(batch_path),
                "runner_dir": str(runner_dir.resolve()),
                "model_name": str(batch_obj.get("model_name") or "") if isinstance(batch_obj, dict) else "",
                "job_count": len(jobs) if isinstance(jobs, list) else 0,
                "status": "waiting_connection",
                "vm_profiles": vm_profiles,
                "storage_mode": storage_mode,
                "retry_forever": bool(retry_forever),
                "vm_retry_interval_sec": int(vm_retry_interval_sec),
                "output_dir": output_dir,
                "created_at": _now_iso(),
                "started_at": _now_iso(),
                "ended_at": None,
                "launcher_path": str(launcher_path) if launcher_path else None,
                "note": "単発起動（Colab VM 接続待ち）",
            }
            self._items.insert(0, item)
            self._save()
            return dict(item)

    def enqueue(
        self,
        runner_dir: Path,
        batch_obj: Any,
        *,
        position: str = "tail",
        vm_profiles: str | None = None,
        storage_mode: str | None = None,
        retry_forever: bool | None = None,
        vm_retry_interval_sec: int | None = None,
        output_dir: str | None = None,
    ) -> dict[str, Any]:
        batch_id, batch_path = save_batch_json(runner_dir, batch_obj)
        with self._lock:
            queued_count = sum(1 for i in self._items if i.get("status") == "queued")
            max_items = int(self._settings.get("max_queue_items", 50))
            if queued_count >= max_items:
                raise ValueError(f"キュー上限件数 ({max_items} 件) に達しているため追加できません。")

            eff_vm = (
                str(self._settings.get("default_vm_profiles", ""))
                if vm_profiles is None or not str(vm_profiles).strip()
                else str(vm_profiles).strip()
            )
            if eff_vm and not _VM_PROFILES_RE.match(eff_vm):
                raise ValueError(f"vm_profiles に許可されていない文字が含まれています: {eff_vm!r}")
            eff_mode = (
                str(self._settings.get("default_storage_mode", "drive"))
                if storage_mode is None or not str(storage_mode).strip()
                else str(storage_mode).strip().lower()
            )
            if eff_mode not in {"drive", "hf"}:
                raise ValueError("storage_mode は 'drive' または 'hf' を指定してください。")
            eff_retry = (
                bool(self._settings.get("default_retry_forever", False))
                if retry_forever is None
                else bool(retry_forever)
            )
            eff_interval = (
                int(self._settings.get("default_vm_retry_interval_sec", 300))
                if vm_retry_interval_sec is None
                else int(vm_retry_interval_sec)
            )
            if eff_retry and eff_interval < 10:
                raise ValueError("vm_retry_interval_sec は 10 秒以上で指定してください。")
            eff_out = (
                str(self._settings.get("default_output_dir", ""))
                if output_dir is None or not str(output_dir).strip()
                else str(output_dir).strip().strip('"').strip("'").strip()
            )

            item_id = f"q-{self._seq:04d}"
            self._seq += 1
            jobs = batch_obj.get("jobs") if isinstance(batch_obj, dict) else []
            item: dict[str, Any] = {
                "id": item_id,
                "batch_id": batch_id,
                "batch_path": str(batch_path),
                "runner_dir": str(runner_dir.resolve()),
                "model_name": str(batch_obj.get("model_name") or "") if isinstance(batch_obj, dict) else "",
                "job_count": len(jobs) if isinstance(jobs, list) else 0,
                "status": "queued",
                "vm_profiles": eff_vm,
                "storage_mode": eff_mode,
                "retry_forever": eff_retry,
                "vm_retry_interval_sec": eff_interval,
                "output_dir": eff_out,
                "created_at": _now_iso(),
                "started_at": None,
                "ended_at": None,
                "launcher_path": None,
                "note": "先頭へ優先追加（待機中）" if position == "head" else "待機中（順次自動開始）",
            }
            if position == "head":
                first_queued = next((idx for idx, it in enumerate(self._items) if it.get("status") == "queued"), None)
                insert_at = first_queued if first_queued is not None else 0
                self._items.insert(insert_at, item)
            else:
                self._items.append(item)
            self._save()
            return dict(item)

    def cancel(self, item_id: str) -> dict[str, Any]:
        with self._lock:
            item = next((i for i in self._items if i.get("id") == item_id), None)
            if item is None:
                raise KeyError(f"キューアイテムが見つかりません: {item_id}")
            if item.get("status") != "queued":
                raise ValueError("キャンセルできるのは待機中（queued）のアイテムのみです。")
            item["status"] = "cancelled"
            item["ended_at"] = _now_iso()
            item["note"] = "ユーザー操作でキャンセル"
            self._save()
            return dict(item)

    def retry(self, item_id: str) -> dict[str, Any]:
        with self._lock:
            item = next((i for i in self._items if i.get("id") == item_id), None)
            if item is None:
                raise KeyError(f"キューアイテムが見つかりません: {item_id}")
            if item.get("status") not in {"failed", "cancelled"}:
                raise ValueError("再投入できるのは失敗またはキャンセル済みのアイテムのみです。")
            item["status"] = "queued"
            item["started_at"] = None
            item["ended_at"] = None
            item["note"] = "再投入済み（待機中）"
            self._items.remove(item)
            self._items.append(item)
            self._save()
            return dict(item)

    def reorder(self, item_id: str, direction: str) -> dict[str, Any]:
        if direction not in {"up", "down"}:
            raise ValueError("direction は 'up' または 'down' を指定してください。")
        with self._lock:
            queued_idxs = [idx for idx, it in enumerate(self._items) if it.get("status") == "queued"]
            cur_pos = next((p for p, idx in enumerate(queued_idxs) if self._items[idx].get("id") == item_id), None)
            if cur_pos is None:
                raise ValueError("並び替えできるのは待機中（queued）のアイテムのみです。")
            target_pos = cur_pos - 1 if direction == "up" else cur_pos + 1
            if 0 <= target_pos < len(queued_idxs):
                a, b = queued_idxs[cur_pos], queued_idxs[target_pos]
                self._items[a], self._items[b] = self._items[b], self._items[a]
                self._save()
            return self.get_snapshot()

    def clear_finished(self) -> int:
        with self._lock:
            before = len(self._items)
            self._items = [i for i in self._items if i.get("status") not in {"completed", "cancelled"}]
            removed = before - len(self._items)
            if removed > 0:
                self._save()
            return removed

    def set_paused(self, paused: bool) -> dict[str, Any]:
        with self._lock:
            self._settings["paused"] = bool(paused)
            self._save()
            return dict(self._settings)

    def update_settings(self, patch: Any) -> dict[str, Any]:
        with self._lock:
            self._settings = _validate_queue_settings_patch(patch, self._settings)
            self._save()
            return dict(self._settings)

    def tick(self) -> dict[str, Any]:
        """キュー状態を1ステップ進める（状態同期＋待機先頭の直列ディスパッチ）。"""
        with self._lock:
            changed = False
            active = next((i for i in self._items if i.get("status") in _ACTIVE_QUEUE_STATUSES), None)
            if active is not None:
                runner_dir = Path(str(active.get("runner_dir") or ""))
                if runner_dir.is_dir():
                    st = self._status_getter(runner_dir)
                    if st.get("is_running"):
                        phase = str(st.get("phase") or "")
                        new_status = "waiting_connection" if phase in _WAITING_PHASES else "running"
                        default_note = (
                            "Colab VM 接続・確保待ち" if new_status == "waiting_connection" else f"実行中 ({phase})"
                        )
                        new_note = str(st.get("last_message") or default_note)
                        if active.get("status") != new_status or active.get("note") != new_note:
                            active["status"] = new_status
                            active["note"] = new_note
                            changed = True
                    else:
                        logs = self._logs_getter(runner_dir, limit=10)
                        matched = next((lg for lg in logs if lg.get("batch_id") == active.get("batch_id")), None)
                        log_status = str(matched.get("status") or "") if matched else ""
                        if log_status == "completed" and matched is not None:
                            active["status"] = "completed"
                            active["ended_at"] = _now_iso()
                            active["note"] = (
                                f"完了 ({matched.get('succeeded_count', 0)}/{matched.get('job_count', 0)} 成功)"
                            )
                            changed = True
                        elif log_status in {"aborted", "failed"}:
                            active["status"] = "failed"
                            active["ended_at"] = _now_iso()
                            active["note"] = f"異常終了 ({log_status})"
                            if self._settings.get("on_failure") == "pause":
                                self._settings["paused"] = True
                            changed = True
                        elif st.get("state") in {"idle", "completed", "aborted"}:
                            # 起動直後（まだロック/ログが出来る前）の誤判定を防ぐため一定時間は待機
                            started_at = active.get("started_at")
                            elapsed = 999.0
                            if started_at:
                                try:
                                    dt = datetime.fromisoformat(str(started_at))
                                    if dt.tzinfo is None:
                                        dt = dt.replace(tzinfo=timezone.utc)
                                    elapsed = (datetime.now(timezone.utc) - dt).total_seconds()
                                except ValueError:
                                    elapsed = 999.0
                            if elapsed >= 20.0:
                                active["status"] = "failed"
                                active["ended_at"] = _now_iso()
                                active["note"] = "実行ログが確認できないまま終了しました"
                                if self._settings.get("on_failure") == "pause":
                                    self._settings["paused"] = True
                                changed = True
                if changed:
                    self._save()
                return self.get_snapshot()

            if not self._settings.get("auto_dispatch", True) or self._settings.get("paused", False):
                return self.get_snapshot()

            next_item = next((i for i in self._items if i.get("status") == "queued"), None)
            if next_item is None:
                return self.get_snapshot()

            runner_dir = Path(str(next_item.get("runner_dir") or ""))
            batch_path = Path(str(next_item.get("batch_path") or ""))
            if not _is_valid_runner_dir(runner_dir) or not batch_path.is_file():
                next_item["status"] = "failed"
                next_item["ended_at"] = _now_iso()
                next_item["note"] = "runner_dir または batch JSON が見つかりません"
                if self._settings.get("on_failure") == "pause":
                    self._settings["paused"] = True
                self._save()
                return self.get_snapshot()

            st = self._status_getter(runner_dir)
            if not st.get("can_launch", False):
                wait_note = str(st.get("block_reason") or "別バッチ実行中のため待機中")
                if next_item.get("note") != wait_note:
                    next_item["note"] = wait_note
                    self._save()
                return self.get_snapshot()

            try:
                launcher_path = self._launcher(
                    runner_dir,
                    batch_path,
                    vm_profiles=str(next_item.get("vm_profiles") or ""),
                    storage_mode=str(next_item.get("storage_mode") or "drive"),
                    retry_forever=bool(next_item.get("retry_forever", False)),
                    vm_retry_interval_sec=int(next_item.get("vm_retry_interval_sec") or 300),
                    output_dir=str(next_item.get("output_dir") or ""),
                )
            except (OSError, ValueError) as exc:
                next_item["status"] = "failed"
                next_item["ended_at"] = _now_iso()
                next_item["note"] = f"起動失敗: {exc}"
                if self._settings.get("on_failure") == "pause":
                    self._settings["paused"] = True
                self._save()
                return self.get_snapshot()

            next_item["status"] = "waiting_connection"
            next_item["started_at"] = _now_iso()
            next_item["launcher_path"] = str(launcher_path)
            next_item["note"] = "起動しました（Colab VM 接続待ち）"
            self._save()
            return self.get_snapshot()


_QUEUE_MANAGER = QueueManager()

DEFAULT_VISION_MODEL = "qwen3.5:4b"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
_MAX_VIDEO_UPLOAD_BYTES = 100 * 1024 * 1024
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def _resolve_ffmpeg_exe() -> str | None:
    return shutil.which("ffmpeg")


def _validate_local_ollama_url(raw_url: str) -> str:
    cleaned = (raw_url or DEFAULT_OLLAMA_URL).strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError("セキュリティのため ollama_url は 127.0.0.1 または localhost のみ指定できます。")
    return cleaned


def _probe_video_duration_sec(video_path: Path, ffmpeg_bin: str) -> float:
    ffprobe_bin = shutil.which("ffprobe")
    if ffprobe_bin:
        try:
            proc = subprocess.run(
                [
                    ffprobe_bin,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(video_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            val = float((proc.stdout or "").strip())
            if val > 0:
                return val
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-i", str(video_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        m = _DURATION_RE.search((proc.stderr or "") + "\n" + (proc.stdout or ""))
        if m:
            hours, mins, secs = int(m.group(1)), int(m.group(2)), float(m.group(3))
            total = hours * 3600 + mins * 60 + secs
            if total > 0:
                return total
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return 5.0


def extract_video_keyframes(
    video_path: Path,
    out_dir: Path,
    *,
    num_frames: int = 5,
    max_side: int = 640,
    ffmpeg_bin: str | None = None,
) -> tuple[list[Path], float]:
    """`ffmpeg` で動画から等間隔の縮小キーフレーム JPEG を抽出する。"""
    exe = ffmpeg_bin or _resolve_ffmpeg_exe()
    if not exe:
        raise RuntimeError("ffmpeg が見つかりません。PATH に ffmpeg を追加してください。")
    duration = _probe_video_duration_sec(video_path, exe)
    count = max(2, min(int(num_frames), 12))
    side = max(256, min(int(max_side), 1280))
    out_dir.mkdir(parents=True, exist_ok=True)
    frames: list[Path] = []
    for idx in range(count):
        ratio = 0.05 + (0.90 * idx / (count - 1))
        ts = max(0.0, duration * ratio)
        out_path = out_dir / f"frame_{idx + 1:02d}.jpg"
        proc = subprocess.run(
            [
                exe,
                "-y",
                "-ss",
                f"{ts:.3f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({side},iw)':'min({side},ih)':force_original_aspect_ratio=decrease",
                "-q:v",
                "4",
                str(out_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
            frames.append(out_path)
    if not frames:
        raise RuntimeError("ffmpeg でキーフレームを抽出できませんでした。動画形式を確認してください。")
    return frames, round(duration, 2)


def build_video_analysis_prompt(model_type: str, duration_sec: float, num_frames: int) -> str:
    """選択中モデル形式の構造化 JSON を出力させる VLM プロンプトを構築する。"""
    dur_str = f"{duration_sec:.1f}"
    if model_type == "minimax_h3_ref2va":
        schema = (
            '{"sections": {'
            '"subject_definitions": "...", '
            '"summary": "...", '
            '"retention_analysis": "...", '
            '"detailed_description": "...", '
            '"overall_soundscape": "...", '
            '"non_diegetic_music": "N/A"'
            "}}"
        )
        guide = (
            "MiniMax H3 Ref2VA 形式。"
            "`detailed_description` は `[Shot 1] (00:00.000-00:XX.XXX)` 形式で"
            "時系列の動作・カメラワーク・表情変化を記述。"
            "外観の過剰説明より、動作・リズム・ライティング・物理挙動を中心に書く。"
        )
    elif model_type == "minimax_h3_i2v":
        schema = (
            '{"sections": {'
            '"alignment": "For the target video, at 0.00 seconds, '
            '<Picture 1> is fully referenced as the opening frame.", '
            '"integrated_multimodal_description": "...", '
            '"overall_soundscape": "...", '
            '"non_diegetic_music": "N/A"'
            "}}"
        )
        guide = (
            "MiniMax H3 I2V (FL2VA) 形式。"
            "`integrated_multimodal_description` は `[Shot 1] (00:00.000-00:XX.XXX)` 形式で"
            "英語で時系列の動作・カメラ・光を描写。"
            "画像で固定される服装説明は最小限にし、動きと変化に集中する。"
        )
    elif model_type == "ltx23":
        schema = '{"sections": {"positive": "...", "negative": "blurry, low quality, still frame, watermark, text"}}'
        guide = "LTX-2.3 形式。`positive` は英語で動き・フレーミング・ライティング・カメラ安定性・音を描写。"
    else:
        schema = '{"raw_prompt": "..."}'
        guide = "英語で簡潔かつ再現性の高い動画生成プロンプト（動き・カメラ・ライティング・質感）を記述。"

    return (
        f"You are analyzing {num_frames} chronological keyframes extracted from a {dur_str}-second video.\n"
        "Infer the motion, posture transitions, camera work, lighting, and atmosphere across the sequence.\n"
        f"Format requirement: {guide}\n"
        f"Return ONLY valid JSON matching this schema (no markdown fences, no extra commentary):\n{schema}"
    )


def _parse_json_from_llm_text(text: str) -> dict[str, Any]:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if m:
        obj = json.loads(m.group(0))
        if isinstance(obj, dict):
            return obj
    return {"raw_prompt": cleaned}


def call_ollama_vision(
    frame_paths: list[Path],
    prompt: str,
    *,
    model: str = DEFAULT_VISION_MODEL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    think: bool = False,
    timeout_sec: int = 120,
) -> str:
    """ローカル Ollama `/api/chat` にキーフレーム画像配列を送って応答テキストを返す。"""
    base_url = _validate_local_ollama_url(ollama_url)
    images_b64 = [base64.b64encode(p.read_bytes()).decode("ascii") for p in frame_paths]
    payload: dict[str, Any] = {
        "model": model.strip() or DEFAULT_VISION_MODEL,
        "stream": False,
        "think": bool(think),
        "messages": [
            {
                "role": "user",
                "content": prompt,
                "images": images_b64,
            }
        ],
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/api/chat",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"Ollama HTTP {exc.code}: {detail}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Ollama 接続エラー: {exc}") from exc

    parsed = json.loads(raw)
    message = parsed.get("message") if isinstance(parsed, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("Ollama から有効なテキスト応答が返りませんでした。")
    return content


def analyze_video_file(
    video_path: Path,
    *,
    model_type: str = "minimax_h3_i2v",
    ollama_model: str = DEFAULT_VISION_MODEL,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    num_frames: int = 5,
    max_side: int = 640,
    think: bool = False,
    extractor: Any = extract_video_keyframes,
    vision_caller: Any = call_ollama_vision,
) -> dict[str, Any]:
    """動画ファイルからキーフレーム抽出＋ローカル Ollama VLM で構造化プロンプトを生成する。"""
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="vps_frames_") as tmp_dir:
        frames, duration_sec = extractor(
            video_path,
            Path(tmp_dir),
            num_frames=num_frames,
            max_side=max_side,
        )
        t1 = time.monotonic()
        prompt = build_video_analysis_prompt(model_type, duration_sec, len(frames))
        response_text = vision_caller(
            frames,
            prompt,
            model=ollama_model,
            ollama_url=ollama_url,
            think=think,
        )
        t2 = time.monotonic()

    parsed = _parse_json_from_llm_text(response_text)
    sections = parsed.get("sections") if isinstance(parsed.get("sections"), dict) else None
    raw_prompt = parsed.get("raw_prompt") if isinstance(parsed.get("raw_prompt"), str) else ""
    return {
        "model_type": model_type,
        "ollama_model": ollama_model,
        "duration_sec": duration_sec,
        "frame_count": len(frames),
        "extract_sec": round(t1 - t0, 2),
        "inference_sec": round(t2 - t1, 2),
        "elapsed_sec": round(t2 - t0, 2),
        "sections": sections,
        "raw_prompt": raw_prompt if sections is None else "",
        "raw_response": response_text[:2000],
    }


class LocalServerHandler(BaseHTTPRequestHandler):
    """Video Prompt Manager ローカル API ハンドラ。"""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        logger.info("%s - %s", self.address_string(), format % args)

    def _send_cors_headers(self) -> None:
        allowed = _is_allowed_origin(self.headers.get("Origin"))
        if allowed:
            self.send_header("Access-Control-Allow-Origin", allowed)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Vary", "Origin")

    def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, max_bytes: int = 10 * 1024 * 1024) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        length = int(raw_len)
        if length <= 0 or length > max_bytes:
            limit_mb = max_bytes // (1024 * 1024)
            raise ValueError(f"リクエストボディが空、または上限 ({limit_mb}MB) を超えています。")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON オブジェクトを送信してください。")
        return data

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path in {"/", "/video_prompt_saver.html"}:
            if not HTML_PATH.is_file():
                self._send_json(
                    {"ok": False, "error": "video_prompt_saver.html が見つかりません。"},
                    HTTPStatus.NOT_FOUND,
                )
                return
            html = HTML_PATH.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if parsed.path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "server": "video_prompt_saver",
                    "version": "0.1.0",
                    "base_dir": str(BASE_DIR),
                    "default_runner_dir": load_default_runner_dir(),
                    "default_prompts_dir": str(BASE_DIR / "data" / "prompts"),
                }
            )
            return

        if parsed.path == "/api/logs":
            qs = parse_qs(parsed.query)
            raw_runner = (qs.get("runner_dir") or [""])[0]
            raw_limit = (qs.get("limit") or ["10"])[0]
            try:
                runner_dir = _validate_runner_dir(raw_runner)
                limit = int(raw_limit)
                logs = list_execution_logs(runner_dir, limit=limit)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "logs": logs})
            return

        if parsed.path == "/api/status":
            qs = parse_qs(parsed.query)
            raw_runner = (qs.get("runner_dir") or [""])[0]
            try:
                runner_dir = _validate_runner_dir(raw_runner)
                st = get_live_status(runner_dir)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, **st})
            return

        if parsed.path == "/api/queue":
            qs = parse_qs(parsed.query)
            raw_runner = (qs.get("runner_dir") or [""])[0]
            q_runner_dir: Path | None = None
            if raw_runner.strip():
                try:
                    q_runner_dir = _validate_runner_dir(raw_runner)
                except ValueError:
                    q_runner_dir = None
            self._send_json({"ok": True, **_QUEUE_MANAGER.get_snapshot(runner_dir=q_runner_dir)})
            return

        if parsed.path == "/api/queue/settings":
            self._send_json({"ok": True, "settings": _QUEUE_MANAGER.get_snapshot()["settings"]})
            return

        self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        max_bytes = _MAX_VIDEO_UPLOAD_BYTES if parsed.path == "/api/video/analyze" else 10 * 1024 * 1024
        try:
            body = self._read_json_body(max_bytes=max_bytes)
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/video/analyze":
            raw_b64 = body.get("video_base64")
            if not isinstance(raw_b64, str) or not raw_b64.strip():
                self._send_json({"ok": False, "error": "video_base64 を指定してください。"}, HTTPStatus.BAD_REQUEST)
                return
            filename = str(body.get("filename") or "input.mp4")
            suffix = Path(filename).suffix.lower()
            if suffix not in {".mp4", ".webm", ".mov", ".mkv"}:
                suffix = ".mp4"
            model_type = str(body.get("model_type") or "minimax_h3_i2v").strip()
            ollama_model = str(body.get("ollama_model") or DEFAULT_VISION_MODEL).strip()
            ollama_url = str(body.get("ollama_url") or DEFAULT_OLLAMA_URL).strip()
            num_frames = int(body.get("num_frames") or 5)
            max_side = int(body.get("max_side") or 640)
            think = bool(body.get("think", False))
            try:
                _validate_local_ollama_url(ollama_url)
                b64_payload = raw_b64.split(",", 1)[1] if "," in raw_b64[:80] else raw_b64
                video_bytes = base64.b64decode(b64_payload, validate=False)
                if not video_bytes:
                    raise ValueError("動画データが空です。")
                with tempfile.TemporaryDirectory(prefix="vps_video_") as tmp_dir:
                    video_path = Path(tmp_dir) / f"input{suffix}"
                    video_path.write_bytes(video_bytes)
                    result = analyze_video_file(
                        video_path,
                        model_type=model_type,
                        ollama_model=ollama_model,
                        ollama_url=ollama_url,
                        num_frames=num_frames,
                        max_side=max_side,
                        think=think,
                    )
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            except RuntimeError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self._send_json({"ok": True, **result})
            return

        # --- キュー API（runner_dir 不要または任意） ---
        if parsed.path == "/api/queue/pause":
            settings = _QUEUE_MANAGER.set_paused(True)
            self._send_json({"ok": True, "settings": settings, **_QUEUE_MANAGER.get_snapshot()})
            return

        if parsed.path == "/api/queue/resume":
            settings = _QUEUE_MANAGER.set_paused(False)
            snapshot = _QUEUE_MANAGER.tick()
            self._send_json({"ok": True, "settings": settings, **snapshot})
            return

        if parsed.path == "/api/queue/clear-finished":
            removed = _QUEUE_MANAGER.clear_finished()
            self._send_json({"ok": True, "removed": removed, **_QUEUE_MANAGER.get_snapshot()})
            return

        if parsed.path == "/api/queue/settings":
            patch = body.get("settings", body)
            try:
                settings = _QUEUE_MANAGER.update_settings(patch)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "settings": settings, **_QUEUE_MANAGER.get_snapshot()})
            return

        if parsed.path == "/api/queue/reorder":
            item_id = str(body.get("id") or "").strip()
            direction = str(body.get("direction") or "").strip().lower()
            try:
                snapshot = _QUEUE_MANAGER.reorder(item_id, direction)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, **snapshot})
            return

        if parsed.path == "/api/queue/cancel":
            item_id = str(body.get("id") or "").strip()
            try:
                item = _QUEUE_MANAGER.cancel(item_id)
            except KeyError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.NOT_FOUND)
                return
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "item": item, **_QUEUE_MANAGER.get_snapshot()})
            return

        if parsed.path == "/api/queue/retry":
            item_id = str(body.get("id") or "").strip()
            try:
                item = _QUEUE_MANAGER.retry(item_id)
            except KeyError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.NOT_FOUND)
                return
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "item": item, **_QUEUE_MANAGER.get_snapshot()})
            return

        if parsed.path == "/api/queue/enqueue":
            try:
                runner_dir = _validate_runner_dir(str(body.get("runner_dir") or ""))
                position = str(body.get("position") or "tail").strip().lower()
                if position not in {"tail", "head"}:
                    raise ValueError("position は 'tail' または 'head' を指定してください。")
                raw_interval = body.get("vm_retry_interval_sec")
                vm_retry_interval_sec = int(raw_interval) if raw_interval not in (None, "") else None
                item = _QUEUE_MANAGER.enqueue(
                    runner_dir,
                    body.get("batch"),
                    position=position,
                    vm_profiles=None if body.get("vm_profiles") is None else str(body.get("vm_profiles")),
                    storage_mode=None if body.get("storage_mode") is None else str(body.get("storage_mode")),
                    retry_forever=None if body.get("retry_forever") is None else bool(body.get("retry_forever")),
                    vm_retry_interval_sec=vm_retry_interval_sec,
                    output_dir=None if body.get("output_dir") is None else str(body.get("output_dir")),
                )
                snapshot = _QUEUE_MANAGER.tick()
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "item": item, **snapshot})
            return

        try:
            runner_dir = _validate_runner_dir(str(body.get("runner_dir") or ""))
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/batch/save":
            try:
                batch_id, batch_path = save_batch_json(runner_dir, body.get("batch"))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"ok": True, "batch_id": batch_id, "batch_path": str(batch_path)})
            return

        if parsed.path == "/api/batch/dry-run":
            try:
                batch_id, batch_path = save_batch_json(runner_dir, body.get("batch"))
                vm_profiles = str(body.get("vm_profiles") or "").strip()
                if vm_profiles and not _VM_PROFILES_RE.match(vm_profiles):
                    raise ValueError("vm_profiles の形式が不正です。")
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            rel_batch = batch_path.resolve().relative_to(runner_dir.resolve()).as_posix()
            cmd = [
                _resolve_uv_exe(),
                "--directory",
                str(runner_dir),
                "run",
                "--no-sync",
                "python",
                "scripts/run_batch.py",
                "--batch",
                rel_batch,
                "--dry-run",
            ]
            if vm_profiles:
                cmd.extend(["--vm-profiles", vm_profiles])
            storage_mode = str(body.get("storage_mode") or "drive").strip().lower()
            if storage_mode in {"drive", "hf"}:
                cmd.extend(["--storage-mode", storage_mode])
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=90,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                self._send_json({"ok": False, "error": f"dry-run 実行失敗: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            summary: dict[str, Any] | None = None
            if proc.stdout.strip():
                try:
                    parsed_out = json.loads(proc.stdout)
                    if isinstance(parsed_out, dict):
                        summary = parsed_out
                except json.JSONDecodeError:
                    summary = None
            self._send_json(
                {
                    "ok": proc.returncode == 0,
                    "batch_id": batch_id,
                    "batch_path": str(batch_path),
                    "exit_code": proc.returncode,
                    "summary": summary,
                    "stdout": proc.stdout[-4000:],
                    "stderr": proc.stderr[-4000:],
                }
            )
            return

        if parsed.path == "/api/status/clear-stale-lock":
            try:
                result = clear_stale_lock(runner_dir)
            except RuntimeError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.CONFLICT)
                return
            self._send_json(result)
            return

        if parsed.path == "/api/batch/launch":
            cur_status = get_live_status(runner_dir)
            if not cur_status["can_launch"]:
                self._send_json(
                    {
                        "ok": False,
                        "error": cur_status["block_reason"] or "別バッチが実行中のため起動できません。",
                        "status": cur_status,
                    },
                    HTTPStatus.CONFLICT,
                )
                return
            try:
                batch_id, batch_path = save_batch_json(runner_dir, body.get("batch"))
                vm_profiles = str(body.get("vm_profiles") or "").strip()
                storage_mode = str(body.get("storage_mode") or "drive").strip().lower()
                retry_forever = bool(body.get("retry_forever", False))
                raw_interval = body.get("vm_retry_interval_sec", 300)
                vm_retry_interval_sec = int(raw_interval) if raw_interval not in (None, "") else 300
                output_dir = str(body.get("output_dir") or "").strip()
                ps1_content = build_launch_ps1(
                    runner_dir,
                    batch_path,
                    vm_profiles=vm_profiles,
                    storage_mode=storage_mode,
                    retry_forever=retry_forever,
                    vm_retry_interval_sec=vm_retry_interval_sec,
                    output_dir=output_dir,
                )
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            ps1_path = batch_path.with_suffix(".launch.ps1")
            ps1_path.write_text(ps1_content, encoding="utf-8-sig")
            pwsh_bin = _resolve_powershell_exe()
            popen_kwargs = build_launch_popen_kwargs()
            try:
                subprocess.Popen(
                    [pwsh_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1_path)],
                    **popen_kwargs,
                )
            except OSError as exc:
                self._send_json({"ok": False, "error": f"PowerShell 起動失敗: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            _QUEUE_MANAGER.record_external_launch(
                runner_dir,
                batch_id,
                batch_path,
                body.get("batch"),
                vm_profiles=vm_profiles,
                storage_mode=storage_mode,
                retry_forever=retry_forever,
                vm_retry_interval_sec=vm_retry_interval_sec,
                output_dir=output_dir,
                launcher_path=ps1_path,
            )
            self._send_json(
                {
                    "ok": True,
                    "batch_id": batch_id,
                    "batch_path": str(batch_path),
                    "launcher_path": str(ps1_path),
                }
            )
            return

        self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    parser = argparse.ArgumentParser(description="Video Prompt Manager ローカル起動サーバー")
    parser.add_argument("--host", default=DEFAULT_HOST, help="バインドホスト（既定: 127.0.0.1）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="ポート番号（既定: 8787）")
    parser.add_argument("--no-browser", action="store_true", help="起動時にブラウザを自動で開かない")
    args = parser.parse_args(argv)
    if args.host not in {"127.0.0.1", "localhost"}:
        logger.error("セキュリティのため 127.0.0.1 または localhost のみ指定できます。")
        return 1

    stop_event = threading.Event()

    def _worker_loop() -> None:
        while not stop_event.is_set():
            try:
                _QUEUE_MANAGER.tick()
            except Exception:  # noqa: BLE001
                logger.exception("キューワーカーの更新処理で例外が発生しました。")
            poll_sec = int(_QUEUE_MANAGER.get_snapshot()["settings"].get("poll_interval_sec", 10))
            stop_event.wait(max(3, min(poll_sec, 120)))

    worker_thread = threading.Thread(target=_worker_loop, name="ccr-queue-worker", daemon=True)
    worker_thread.start()

    url = f"http://{args.host}:{args.port}/"
    server = ThreadingHTTPServer((args.host, args.port), LocalServerHandler)
    logger.info("Video Prompt Manager サーバー起動: %s (停止: Ctrl+C)", url)
    if not args.no_browser:
        webbrowser.open(url, new=2)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("サーバーを停止します。")
    finally:
        stop_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
