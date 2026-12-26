#!/usr/bin/env python3
"""Video Prompt Manager 用の軽量ローカル起動サーバー（Python 標準ライブラリのみ）。

- `127.0.0.1` のみバインドし、外部ネットワークへは公開しません。
- `video_prompt_saver.html` の配信、バッチ JSON 保存、`--dry-run` 検証、
  対話型 PowerShell ウィンドウでの本番起動、および `logs/batch_*.json` 閲覧を提供します。
"""

from __future__ import annotations

import argparse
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
from typing import Any
from urllib.parse import parse_qs, urlparse
import webbrowser

BASE_DIR = Path(__file__).resolve().parent
HTML_PATH = BASE_DIR / "video_prompt_saver.html"
LOCAL_CONFIG_PATH = BASE_DIR / "local_config.json"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_VM_PROFILES_RE = re.compile(r"^[A-Za-z0-9_:, -]{0,80}$")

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
    active_command = active_command_getter() if (has_lock or is_log_active) else None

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

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        length = int(raw_len)
        if length <= 0 or length > 10 * 1024 * 1024:
            raise ValueError("リクエストボディが空、または上限 (10MB) を超えています。")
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

        self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        try:
            body = self._read_json_body()
            runner_dir = _validate_runner_dir(str(body.get("runner_dir") or ""))
        except (ValueError, json.JSONDecodeError) as exc:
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
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
