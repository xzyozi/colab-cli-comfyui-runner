"""Colab VM・CUライフサイクル制御および動的SSH/SCPトランスポート（CCR-DD-001 C-001）。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import io
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
from typing import Any, Protocol
import webbrowser

from colab_cli_comfyui_runner.errors import (
    PreflightCuError,
    SetupComfyError,
    SetupDriveMissingError,
    VmProvisionError,
)

logger = logging.getLogger(__name__)

_CU_LABEL_RE = re.compile(r"(?i)(?:remaining|balance|available|compute\s*units?|cu)\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)")
_NUMBER_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)")
_NO_SESSION_MARKERS = ("no active", "no running", "no sessions", "none", "0 sessions")
_SSH_429_MARKERS = ("Already-active SSH session", "HTTP 429", "SSH session limit reached")
_SSH_MAX_ATTEMPTS = 5
_SSH_429_RETRY_DELAYS_SEC: tuple[float, ...] = (5.0, 10.0, 15.0, 20.0)
_DRIVEMOUNT_MAX_ATTEMPTS = 3
_DRIVEMOUNT_RETRY_DELAY_SEC = 10.0
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_DRIVE_AUTH_URL_RE = re.compile(r"(https://accounts\.google\.com/o/oauth2/v2/auth\S+)")
_DRIVE_OPENED_MARKER = "Opened the authorization page"
_DRIVE_PRESS_ENTER_MARKER = "Press Enter after you have granted access"
_DRIVE_MOUNTED_MARKER = "Mounted at /content/drive"
_DRIVEMOUNT_FAILURE_MARKERS = (
    "ValueError: mount failed",
    "Drive credentials could not be propagated",
)
_DRIVEMOUNT_VALUE_ERROR_RE = re.compile(r"ValueError\s*:\s*mount failed")


def _detect_drivemount_failure(output: str) -> str | None:
    """ANSI 制御文字を除去した上で `colab drivemount` 出力から失敗マーカーを検出する。"""
    plain = _ANSI_ESCAPE_RE.sub("", output)
    for marker in _DRIVEMOUNT_FAILURE_MARKERS:
        if marker in plain:
            return marker
    if _DRIVEMOUNT_VALUE_ERROR_RE.search(plain):
        return "ValueError: mount failed"
    return None


def _find_chromium_executable() -> str | None:
    """前面ウィンドウ起動 (--new-window) に使う Chrome / Edge 実行ファイルを探索する。"""
    for candidate_name in ("chrome", "google-chrome", "msedge"):
        found = shutil.which(candidate_name)
        if found:
            return found
    if sys.platform == "win32":
        for path_str in (
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ):
            if Path(path_str).is_file():
                return path_str
    return None


def open_url_in_foreground(url: str) -> bool:
    """認可URLをブラウザの新しいウィンドウで前面に開く。"""
    browser_bin = _find_chromium_executable()
    if browser_bin is not None:
        try:
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "start_new_session": True,
            }
            if sys.platform == "win32":
                startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
                if callable(startupinfo_cls):
                    startupinfo = startupinfo_cls()
                    startupinfo.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 1))
                    startupinfo.wShowWindow = int(getattr(subprocess, "SW_SHOWNORMAL", 1))
                    popen_kwargs["startupinfo"] = startupinfo
            subprocess.Popen([browser_bin, "--new-window", url], **popen_kwargs)
            return True
        except OSError:
            logger.warning(
                "--new-window でのブラウザ起動に失敗したため既定ハンドラへフォールバックします。", exc_info=True
            )
    if sys.platform == "win32":
        startfile = getattr(os, "startfile", None)
        if callable(startfile):
            try:
                startfile(url)
                return True
            except OSError:
                logger.warning(
                    "os.startfile でのブラウザ起動に失敗したため webbrowser へフォールバックします。", exc_info=True
                )
    try:
        return bool(webbrowser.open(url, new=2, autoraise=True))
    except Exception:
        logger.warning("ブラウザの自動起動に失敗しました。", exc_info=True)
        return False


def _ssh_429_retry_delay(attempt: int) -> float:
    idx = min(max(attempt - 1, 0), len(_SSH_429_RETRY_DELAYS_SEC) - 1)
    return _SSH_429_RETRY_DELAYS_SEC[idx]


def _build_setup_tar_bytes(
    files: Sequence[Path],
    required_drive_assets: Sequence[str],
    *,
    hf_assets: Sequence[tuple[str, str, int]] = (),
) -> bytes:
    """配送ファイル群と `required_assets.txt`（および任意で `hf_assets.tsv`）を LF 改行 tar へまとめる。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for file_path in files:
            data = file_path.read_bytes()
            if file_path.suffix.lower() in {".sh", ".txt"}:
                data = data.replace(b"\r\n", b"\n")
            info = tarfile.TarInfo(name=file_path.name)
            info.size = len(data)
            info.mode = 0o755 if file_path.suffix == ".sh" else 0o644
            tf.addfile(info, io.BytesIO(data))
        assets_bytes = ("\n".join(required_drive_assets) + "\n").encode("utf-8")
        assets_info = tarfile.TarInfo(name="required_assets.txt")
        assets_info.size = len(assets_bytes)
        assets_info.mode = 0o644
        tf.addfile(assets_info, io.BytesIO(assets_bytes))
        if hf_assets:
            hf_lines = [f"{path}\t{url}\t{min_bytes}" for path, url, min_bytes in hf_assets]
            hf_bytes = ("\n".join(hf_lines) + "\n").encode("utf-8")
            hf_info = tarfile.TarInfo(name="hf_assets.tsv")
            hf_info.size = len(hf_bytes)
            hf_info.mode = 0o644
            tf.addfile(hf_info, io.BytesIO(hf_bytes))
    return buf.getvalue()


def bring_browser_to_foreground() -> bool:
    """既に起動中の Chrome / Edge ウィンドウを前面化する（二重タブ起動なしで認可画面を見せる）。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        windll = getattr(ctypes, "windll", None)
        winfunctype = getattr(ctypes, "WINFUNCTYPE", None)
        if windll is None or winfunctype is None:
            return False
        user32 = windll.user32
        matched_hwnd: list[int] = []
        target_keywords = ("sign in", "google accounts", "ログイン", "google chrome", "microsoft edge")

        @winfunctype(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.lower()
            if any(k in title for k in target_keywords):
                matched_hwnd.append(hwnd)
                if any(k in title for k in ("sign in", "google accounts", "ログイン")):
                    return False
            return True

        user32.EnumWindows(_enum_cb, 0)
        if not matched_hwnd:
            return False
        hwnd = matched_hwnd[0]
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        logger.warning("既存ブラウザウィンドウの前面化に失敗しました。", exc_info=True)
        return False


def send_desktop_notification(title: str, message: str) -> bool:
    """Windows トースト通知を非同期送信する（非 Windows / 失敗時は静かに False）。"""
    if sys.platform != "win32":
        return False
    pwsh_bin = shutil.which("powershell") or shutil.which("pwsh")
    if pwsh_bin is None:
        return False
    safe_title = title.replace("'", "''")
    safe_msg = message.replace("'", "''")
    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] > $null; "
        "$tpl = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$nodes = $tpl.GetElementsByTagName('text'); "
        f"$nodes.Item(0).AppendChild($tpl.CreateTextNode('{safe_title}')) > $null; "
        f"$nodes.Item(1).AppendChild($tpl.CreateTextNode('{safe_msg}')) > $null; "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($tpl); "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'Colab ComfyUI Runner').Show($toast)"
    )
    try:
        subprocess.Popen(
            [pwsh_bin, "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError:
        logger.warning("デスクトップ通知の送信に失敗しました。", exc_info=True)
        return False


def _is_ssh_429(stderr_text: str) -> bool:
    return any(marker in stderr_text for marker in _SSH_429_MARKERS)


def _strip_colab_notices(output: str) -> str:
    return "\n".join(line for line in output.splitlines() if not line.strip().lower().startswith("[colab]"))


def parse_cu_usage(output: str) -> float:
    """`colab usage` の標準出力から残高CU数値を抽出する。

    Args:
        output: `colab usage` の標準出力文字列。

    Returns:
        残高CU数値（0.0以上）。

    Raises:
        PreflightCuError: 出力からCU残高を解釈できない場合。
    """
    stripped = _strip_colab_notices(output).strip()
    if not stripped:
        raise PreflightCuError("colab usage の出力が空です。")

    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, dict):
        for key in ("remaining_cu", "remaining", "balance", "available_cu", "compute_units", "cu"):
            val = parsed.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) >= 0.0:
                return float(val)

    match = _CU_LABEL_RE.search(stripped)
    if match:
        return float(match.group(1))

    numbers = _NUMBER_RE.findall(stripped)
    if len(numbers) == 1:
        return float(numbers[0])

    raise PreflightCuError("colab usage の出力からCU残高を解析できませんでした。")


def parse_sessions(output: str) -> set[str]:
    """`colab sessions` の標準出力からアクティブセッション名集合を抽出する。

    Args:
        output: `colab sessions` の標準出力文字列。

    Returns:
        稼働中セッション名の集合。
    """
    stripped = _strip_colab_notices(output).strip()
    if not stripped:
        return set()

    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, list):
        names: set[str] = set()
        for entry in parsed:
            if isinstance(entry, str) and entry.strip():
                names.add(entry.strip())
            elif isinstance(entry, dict):
                name = entry.get("name") or entry.get("session_name") or entry.get("id")
                if isinstance(name, str) and name.strip():
                    names.add(name.strip())
        return names

    sessions: set[str] = set()
    for line in stripped.splitlines():
        clean = line.strip()
        if not clean:
            continue
        lower = clean.lower()
        if lower.startswith("[colab]"):
            continue
        if any(marker in lower for marker in _NO_SESSION_MARKERS):
            continue
        if clean.startswith(("-", "=")) or lower.startswith(("name ", "session", "id ")):
            continue
        token = clean.split()[0]
        if token:
            sessions.add(token)
    return sessions


def build_ssh_options(session_name: str, ssh_key_path: Path, *, force: bool = False) -> list[str]:
    """動的 `session_name` と秘密鍵絶対パスから OpenSSH オプション配列を生成する。

    Args:
        session_name: Colab セッション名。
        ssh_key_path: `ed25519` 秘密鍵のパス（ログ出力禁止）。
        force: 既存の残存SSHセッションを強制解放 (`--force`) して接続するかどうか。

    Returns:
        `ssh` / `scp` に渡す `-o ...` オプションのリスト。
    """
    abs_key = str(ssh_key_path.expanduser().resolve())
    null_hosts = "NUL" if sys.platform == "win32" else "/dev/null"
    force_arg = " --force" if force else ""
    proxy_cmd = f'colab ssh --proxy-mode{force_arg} -s {session_name} -i "{abs_key}"'
    return [
        "-i",
        abs_key,
        "-o",
        f"ProxyCommand={proxy_cmd}",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        f"UserKnownHostsFile={null_hosts}",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=10",
        "-o",
        "BatchMode=yes",
    ]


class TunnelHandle(Protocol):
    """確立済みSSHポートフォワーディングプロセスの制御ハンドル。"""

    def close(self) -> None:
        """SSHトンネルプロセスを終了する。"""


class ColabCliRunner(Protocol):
    """`google-colab-cli` コマンド実行Seam（L1テスト差し替え境界）。"""

    def get_usage(self, *, timeout_sec: int = 30) -> float:
        """現在のCU残高を取得する。"""

    def list_sessions(self, *, timeout_sec: int = 30) -> set[str]:
        """現在のアクティブセッション名一覧を取得する。"""

    def new_session(
        self,
        session_name: str,
        *,
        gpu: str = "A100",
        high_mem: bool = True,
        timeout_sec: int = 300,
    ) -> None:
        """新規Colabセッションを起動する。"""

    def drivemount(self, session_name: str, *, timeout_sec: int = 600) -> None:
        """Colab VMへGoogle Driveをマウントする。"""

    def stop_session(self, session_name: str, *, timeout_sec: int = 60) -> None:
        """指定セッションを停止する。"""


class SshTransport(Protocol):
    """OpenSSH / SCP トランスポートSeam（L1テスト差し替え境界）。"""

    def start_tunnel(
        self,
        session_name: str,
        ssh_key_path: Path,
        *,
        local_port: int = 8188,
        remote_port: int = 8188,
        timeout_sec: int = 60,
    ) -> TunnelHandle:
        """SSHポートフォワーディングを開始し疎通確認後にハンドルを返す。"""

    def deliver_files(
        self,
        session_name: str,
        ssh_key_path: Path,
        files: Sequence[Path],
        *,
        remote_dir: str = "/tmp/ccr_setup",
        timeout_sec: int = 60,
    ) -> None:
        """`setup.sh` およびモデル依存定義をVM一時領域へ配送する。"""

    def run_remote_setup(
        self,
        session_name: str,
        ssh_key_path: Path,
        *,
        model_name: str,
        drive_root: str,
        required_drive_assets: Sequence[str],
        remote_dir: str = "/tmp/ccr_setup",
        timeout_sec: int = 600,
    ) -> None:
        """VM上で `/tmp/ccr_setup/setup.sh` を実行する。"""


class SubprocessColabCliRunner:
    """サブプロセス経由で `google-colab-cli` (`colab`) を実行する実装。"""

    def __init__(
        self,
        executable: str = "colab",
        *,
        url_opener: Callable[[str], bool] | None = None,
        window_focuser: Callable[[], bool] | None = None,
        notifier: Callable[[str, str], bool] | None = None,
    ) -> None:
        """ランナーを初期化する。

        Args:
            executable: `colab` CLI実行コマンド名。
            url_opener: Drive認可URLをブラウザで開くコールバック（省略時は前面起動ヘルパー）。
            window_focuser: 既に開かれた認可ブラウザウィンドウを前面化するコールバック。
            notifier: デスクトップ通知送信コールバック（省略時は Windows トースト）。
        """
        self._executable = executable
        self._url_opener: Callable[[str], bool] = url_opener or open_url_in_foreground
        self._window_focuser: Callable[[], bool] = window_focuser or bring_browser_to_foreground
        self._notifier: Callable[[str, str], bool] = notifier or send_desktop_notification

    def _run(
        self,
        args: list[str],
        *,
        timeout_sec: int,
        capture_output: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [self._executable, *args]
        try:
            return subprocess.run(
                cmd,
                capture_output=capture_output,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise VmProvisionError(f"colab CLI 実行に失敗しました ({' '.join(args)}): {exc}") from exc

    def get_usage(self, *, timeout_sec: int = 30) -> float:
        """`colab usage` を実行して残高CUを返す。

        Args:
            timeout_sec: コマンドタイムアウト（秒）。

        Returns:
            残高CU値。

        Raises:
            PreflightCuError: CLIが非ゼロ終了または出力解析不可の場合。
        """
        try:
            proc = self._run(["usage"], timeout_sec=timeout_sec)
        except VmProvisionError as exc:
            raise PreflightCuError(str(exc)) from exc
        if proc.returncode != 0:
            raise PreflightCuError(f"colab usage が失敗しました (code={proc.returncode}): {proc.stderr.strip()}")
        return parse_cu_usage(proc.stdout)

    def list_sessions(self, *, timeout_sec: int = 30) -> set[str]:
        """`colab sessions` を実行してセッション集合を返す。

        Args:
            timeout_sec: コマンドタイムアウト（秒）。

        Returns:
            アクティブセッション名の集合。

        Raises:
            VmProvisionError: CLI実行失敗時。
        """
        proc = self._run(["sessions"], timeout_sec=timeout_sec)
        if proc.returncode != 0:
            raise VmProvisionError(f"colab sessions が失敗しました (code={proc.returncode}): {proc.stderr.strip()}")
        return parse_sessions(proc.stdout)

    def new_session(
        self,
        session_name: str,
        *,
        gpu: str = "A100",
        high_mem: bool = True,
        timeout_sec: int = 300,
    ) -> None:
        """`colab new` でスポットVMを起動する。

        Args:
            session_name: セッション識別名。
            gpu: GPU種別（既定: `A100`）。
            high_mem: High-RAM 必須指定。
            timeout_sec: タイムアウト（秒）。

        Raises:
            VmProvisionError: 起動に失敗した場合。
        """
        args = ["new", "-s", session_name, "--gpu", gpu]
        if high_mem:
            args.append("--high-mem")
        proc = self._run(args, timeout_sec=timeout_sec)
        if proc.returncode != 0:
            raise VmProvisionError(
                f"colab new が失敗しました (session={session_name}, code={proc.returncode}): {proc.stderr.strip()}"
            )

    def _run_drivemount_once(self, session_name: str, *, timeout_sec: int) -> tuple[int, str]:
        """`colab drivemount` を1回実行し、出力から認可URLを検知して前面ブラウザで開く。"""
        cmd = [self._executable, "drivemount", "-s", session_name]
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                env=env,
            )
        except OSError as exc:
            raise VmProvisionError(f"colab CLI 実行に失敗しました (drivemount -s {session_name}): {exc}") from exc

        chunks: list[str] = []
        opened_urls: set[str] = set()
        pending_auth_url: str | None = None
        cli_opened_browser = False
        notified_auth = False
        notified_mounted = False

        def _notify_once(kind: str) -> None:
            nonlocal notified_auth, notified_mounted
            if kind == "auth" and not notified_auth:
                notified_auth = True
                self._notifier(
                    "Colab Drive 認証が必要です",
                    "ブラウザで許可を完了し、PowerShell で Enter を押してください。",
                )
            elif kind == "mounted" and not notified_mounted:
                notified_mounted = True
                self._notifier(
                    "Colab Drive マウント完了",
                    "環境復元・動画生成へ自動で進みます。",
                )

        def _maybe_open_pending() -> None:
            nonlocal pending_auth_url
            if pending_auth_url and not cli_opened_browser and pending_auth_url not in opened_urls:
                opened_urls.add(pending_auth_url)
                self._url_opener(pending_auth_url)
            pending_auth_url = None
            _notify_once("auth")

        def _mark_cli_opened() -> None:
            nonlocal cli_opened_browser, pending_auth_url
            if not cli_opened_browser:
                cli_opened_browser = True
                pending_auth_url = None
                self._window_focuser()

        def _pump_output() -> None:
            nonlocal pending_auth_url, cli_opened_browser
            stream = proc.stdout
            if stream is None:
                return
            line_buf = ""
            while True:
                raw: bytes = b""
                if hasattr(stream, "fileno"):
                    try:
                        raw = os.read(stream.fileno(), 4096)
                    except OSError:
                        raw = stream.read(4096)
                else:
                    raw = stream.read(4096)
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                chunks.append(text)
                sys.stderr.write(text)
                sys.stderr.flush()
                line_buf += text
                while "\n" in line_buf:
                    line, line_buf = line_buf.split("\n", 1)
                    plain_line = _ANSI_ESCAPE_RE.sub("", line)
                    if _DRIVE_OPENED_MARKER in plain_line:
                        _mark_cli_opened()
                    match = _DRIVE_AUTH_URL_RE.search(plain_line)
                    if match and not cli_opened_browser:
                        pending_auth_url = match.group(1)
                    if _DRIVE_PRESS_ENTER_MARKER in plain_line:
                        _maybe_open_pending()
                    if _DRIVE_MOUNTED_MARKER in plain_line:
                        _notify_once("mounted")
                # 改行なしの "Press Enter..." 待機状態でも即座にフォールバック判定する
                if line_buf:
                    plain_tail = _ANSI_ESCAPE_RE.sub("", line_buf)
                    if _DRIVE_OPENED_MARKER in plain_tail:
                        _mark_cli_opened()
                    match = _DRIVE_AUTH_URL_RE.search(plain_tail)
                    if match and not cli_opened_browser:
                        pending_auth_url = match.group(1)
                    if _DRIVE_PRESS_ENTER_MARKER in plain_tail:
                        _maybe_open_pending()
                        line_buf = ""
                    elif _DRIVE_MOUNTED_MARKER in plain_tail:
                        _notify_once("mounted")
                        line_buf = ""

        reader = threading.Thread(target=_pump_output, daemon=True)
        reader.start()
        try:
            returncode = proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.wait(timeout=5)
            reader.join(timeout=2)
            raise VmProvisionError(
                f"colab CLI 実行に失敗しました (drivemount -s {session_name}): timed out after {timeout_sec}s"
            ) from exc
        reader.join(timeout=2)
        return returncode, "".join(chunks)

    def drivemount(self, session_name: str, *, timeout_sec: int = 600) -> None:
        """`colab drivemount` で Google Drive をマウントする。

        初回または Drive 権限再承認が必要な場合、`colab drivemount` が対話端末に
        認可 URL と Enter 待ちプロンプトを出すため標準入力を継承しつつ出力を監視し、
        検知した認可 URL を明示的にブラウザ前面へ開く。
        VM起動直後のカーネルWebSocket一時切断やマウント失敗時は最大1回再試行する。

        Args:
            session_name: 対象セッション名。
            timeout_sec: タイムアウト（秒、既定: `colab_cli` 準拠の 600 秒）。

        Raises:
            VmProvisionError: マウントに失敗した場合。
        """
        for attempt in range(1, _DRIVEMOUNT_MAX_ATTEMPTS + 1):
            returncode, output = self._run_drivemount_once(session_name, timeout_sec=timeout_sec)
            failed_marker = _detect_drivemount_failure(output)
            if returncode == 0 and failed_marker is None:
                return
            if attempt < _DRIVEMOUNT_MAX_ATTEMPTS:
                reason = failed_marker or f"code={returncode}"
                self._notifier(
                    "Colab Drive マウント再試行",
                    f"失敗 ({reason}) のため再試行します ({attempt}/{_DRIVEMOUNT_MAX_ATTEMPTS})。",
                )
                logger.warning(
                    "colab drivemount が失敗 (code=%d, marker=%s) したため %.1f秒後に再試行します (%d/%d)。",
                    returncode,
                    failed_marker or "none",
                    _DRIVEMOUNT_RETRY_DELAY_SEC,
                    attempt,
                    _DRIVEMOUNT_MAX_ATTEMPTS,
                )
                time.sleep(_DRIVEMOUNT_RETRY_DELAY_SEC)
                continue
            reason = failed_marker or f"code={returncode}"
            raise VmProvisionError(f"colab drivemount が失敗しました (session={session_name}, {reason})")

    def stop_session(self, session_name: str, *, timeout_sec: int = 60) -> None:
        """`colab stop` でセッションを停止する。

        Args:
            session_name: 停止対象セッション名。
            timeout_sec: タイムアウト（秒）。

        Raises:
            VmProvisionError: 停止コマンドが失敗した場合。
        """
        proc = self._run(["stop", "-s", session_name], timeout_sec=timeout_sec)
        if proc.returncode != 0:
            raise VmProvisionError(
                f"colab stop が失敗しました (session={session_name}, code={proc.returncode}): {proc.stderr.strip()}"
            )


class SubprocessTunnelHandle:
    """`ssh -N -L` バックグラウンドプロセスのハンドル。"""

    def __init__(self, process: subprocess.Popen[str]) -> None:
        """プロセスハンドルを初期化する。

        Args:
            process: 起動済みSSH `Popen` オブジェクト。
        """
        self._process = process

    def close(self) -> None:
        """SSHトンネルプロセスを安全に停止する。"""
        if self._process.poll() is not None:
            return
        self._process.terminate()
        try:
            self._process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait(timeout=5)


def _is_local_port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _resolve_openssh_binary(binary_name: str) -> str:
    found = shutil.which(binary_name)
    if found:
        return found
    if sys.platform == "win32":
        system32_candidate = Path(r"C:\Windows\System32\OpenSSH") / f"{binary_name}.exe"
        if system32_candidate.is_file():
            return str(system32_candidate)
    return binary_name


class OpenSshTransport:
    """OpenSSH / SCP を用いて動的 `ProxyCommand` 経由でVMと通信する実装。"""

    def __init__(self, ssh_bin: str = "ssh", scp_bin: str = "scp", remote_host: str = "root@colab") -> None:
        """トランスポートを初期化する。

        Args:
            ssh_bin: `ssh` 実行ファイル名。
            scp_bin: `scp` 実行ファイル名。
            remote_host: SSHターゲットホスト表記。
        """
        self._ssh_bin = _resolve_openssh_binary(ssh_bin)
        self._scp_bin = _resolve_openssh_binary(scp_bin)
        self._remote_host = remote_host

    @staticmethod
    def _decode_stderr(raw: bytes | str | None) -> str:
        if raw is None:
            return ""
        return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw

    @classmethod
    def _run_ssh_with_429_retry(
        cls,
        cmd_factory: Callable[[bool], list[str]],
        *,
        timeout_sec: int,
        input_bytes: bytes | None = None,
        binary_output: bool = False,
    ) -> subprocess.CompletedProcess[Any]:
        """SSH / SCP コマンドを実行し、HTTP 429 時は `--force` 付きで待機リトライする。"""
        run_kwargs: dict[str, Any] = {
            "capture_output": True,
            "timeout": timeout_sec,
            "check": False,
        }
        if input_bytes is not None:
            run_kwargs["input"] = input_bytes
        elif not binary_output:
            run_kwargs["text"] = True
            run_kwargs["encoding"] = "utf-8"
            run_kwargs["errors"] = "replace"

        for attempt in range(1, _SSH_MAX_ATTEMPTS + 1):
            cmd = cmd_factory(attempt > 1)
            proc = subprocess.run(cmd, **run_kwargs)
            if proc.returncode == 0:
                return proc
            stderr_text = cls._decode_stderr(proc.stderr)
            if attempt < _SSH_MAX_ATTEMPTS and _is_ssh_429(stderr_text):
                delay_sec = _ssh_429_retry_delay(attempt)
                logger.warning(
                    "SSHセッション制限 (HTTP 429) を検知したため %.1f秒後に --force で再試行します (%d/%d)。",
                    delay_sec,
                    attempt,
                    _SSH_MAX_ATTEMPTS,
                )
                time.sleep(delay_sec)
                continue
            return proc
        raise AssertionError("unreachable")  # pragma: no cover

    def start_tunnel(
        self,
        session_name: str,
        ssh_key_path: Path,
        *,
        local_port: int = 8188,
        remote_port: int = 8188,
        timeout_sec: int = 60,
    ) -> TunnelHandle:
        """SSHポート転送バックグラウンドプロセスを起動し、待機する。

        Args:
            session_name: Colab セッション名。
            ssh_key_path: `ed25519` 秘密鍵パス。
            local_port: ローカル転送先ポート。
            remote_port: VM側ポート。
            timeout_sec: トンネル開通待機タイムアウト（秒）。

        Returns:
            開通済み `TunnelHandle`。

        Raises:
            VmProvisionError: プロセス終了またはタイムアウト時。
        """
        for attempt in range(1, _SSH_MAX_ATTEMPTS + 1):
            opts = build_ssh_options(session_name, ssh_key_path, force=attempt > 1)
            cmd = [
                self._ssh_bin,
                "-N",
                "-o",
                "ExitOnForwardFailure=yes",
                "-L",
                f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
                *opts,
                self._remote_host,
            ]
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            except OSError as exc:
                raise VmProvisionError(f"SSHトンネル起動に失敗しました: {exc}") from exc

            handle = SubprocessTunnelHandle(proc)
            deadline = time.monotonic() + timeout_sec
            retry_429 = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    stderr_text = proc.stderr.read() if proc.stderr is not None else ""
                    if attempt < _SSH_MAX_ATTEMPTS and _is_ssh_429(stderr_text):
                        delay_sec = _ssh_429_retry_delay(attempt)
                        logger.warning(
                            "SSHトンネルが HTTP 429 で終了したため %.1f秒後に --force で再試行します (%d/%d)。",
                            delay_sec,
                            attempt,
                            _SSH_MAX_ATTEMPTS,
                        )
                        handle.close()
                        time.sleep(delay_sec)
                        retry_429 = True
                        break
                    raise VmProvisionError(
                        f"SSHトンネルが異常終了しました (code={proc.returncode}): {stderr_text.strip()}"
                    )
                if _is_local_port_open(local_port):
                    return handle
                time.sleep(0.5)

            if retry_429:
                continue
            handle.close()
            raise VmProvisionError(
                f"SSHポート転送 (127.0.0.1:{local_port}) が {timeout_sec}秒以内に疎通しませんでした。"
            )
        raise AssertionError("unreachable")  # pragma: no cover

    def deliver_files(
        self,
        session_name: str,
        ssh_key_path: Path,
        files: Sequence[Path],
        *,
        remote_dir: str = "/tmp/ccr_setup",
        timeout_sec: int = 60,
    ) -> None:
        """動的 `ProxyCommand` 経由で `/tmp/ccr_setup` へファイルを配送する。

        Args:
            session_name: Colab セッション名。
            ssh_key_path: `ed25519` 秘密鍵パス。
            files: 配送するローカルファイル一覧。
            remote_dir: VM側一時配置ディレクトリ。
            timeout_sec: タイムアウト（秒）。

        Raises:
            SetupComfyError: ディレクトリ作成またはSCP転送に失敗した場合。
        """
        if not files:
            return
        try:
            mkdir_proc = self._run_ssh_with_429_retry(
                lambda force: [
                    self._ssh_bin,
                    *build_ssh_options(session_name, ssh_key_path, force=force),
                    self._remote_host,
                    f"mkdir -p {remote_dir}",
                ],
                timeout_sec=timeout_sec,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SetupComfyError(f"VM配送先ディレクトリ作成に失敗しました: {exc}") from exc
        if mkdir_proc.returncode != 0:
            raise SetupComfyError(f"VM配送先ディレクトリ作成エラー: {self._decode_stderr(mkdir_proc.stderr).strip()}")

        try:
            scp_proc = self._run_ssh_with_429_retry(
                lambda force: [
                    self._scp_bin,
                    *build_ssh_options(session_name, ssh_key_path, force=force),
                    *[str(f) for f in files],
                    f"{self._remote_host}:{remote_dir}/",
                ],
                timeout_sec=timeout_sec,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SetupComfyError(f"SCP配送に失敗しました: {exc}") from exc
        if scp_proc.returncode != 0:
            raise SetupComfyError(
                f"SCP配送エラー (code={scp_proc.returncode}): {self._decode_stderr(scp_proc.stderr).strip()}"
            )

    def run_remote_setup(
        self,
        session_name: str,
        ssh_key_path: Path,
        *,
        model_name: str,
        drive_root: str,
        required_drive_assets: Sequence[str],
        remote_dir: str = "/tmp/ccr_setup",
        timeout_sec: int = 600,
    ) -> None:
        """VM上で `/tmp/ccr_setup/setup.sh` を実行し、終了コードに応じた例外を送出する。

        Args:
            session_name: Colab セッション名。
            ssh_key_path: `ed25519` 秘密鍵パス。
            model_name: モデル名。
            drive_root: Driveルートフォルダ名。
            required_drive_assets: 必須モデル相対パス一覧。
            remote_dir: `setup.sh` 配置ディレクトリ。
            timeout_sec: 実行タイムアウト（秒）。

        Raises:
            SetupDriveMissingError: Drive上の必須モデルが不在（終了コード 2）の場合。
            SetupComfyError: その他セットアップ失敗・タイムアウトの場合。
        """
        assets_payload = ("\n".join(required_drive_assets) + "\n").encode("utf-8")
        remote_cmd = (
            f"chmod +x {remote_dir}/setup.sh && "
            f"tr -d '\\r' > {remote_dir}/required_assets.txt && "
            f"bash {remote_dir}/setup.sh "
            f"--model-name {model_name} "
            f"--drive-root {drive_root} "
            f"--setup-dir {remote_dir} "
            f"--assets-file {remote_dir}/required_assets.txt"
        )
        try:
            # Windows上の text=True は stdin 書き込み時に \n を \r\n へ自動変換するため bytes で送信する。
            proc = self._run_ssh_with_429_retry(
                lambda force: [
                    self._ssh_bin,
                    *build_ssh_options(session_name, ssh_key_path, force=force),
                    self._remote_host,
                    remote_cmd,
                ],
                timeout_sec=timeout_sec,
                input_bytes=assets_payload,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SetupComfyError(f"setup.sh リモート実行が失敗・タイムアウトしました: {exc}") from exc

        stderr_text = self._decode_stderr(proc.stderr).strip()
        if proc.returncode == 2:
            raise SetupDriveMissingError(f"Drive必須モデル資産が不足しています: {stderr_text}")
        if proc.returncode != 0:
            raise SetupComfyError(f"setup.sh が失敗しました (code={proc.returncode}): {stderr_text}")

    def deliver_and_run_setup(
        self,
        session_name: str,
        ssh_key_path: Path,
        *,
        files: Sequence[Path],
        model_name: str,
        drive_root: str,
        required_drive_assets: Sequence[str],
        storage_mode: str = "drive",
        hf_assets: Sequence[tuple[str, str, int]] = (),
        remote_dir: str = "/tmp/ccr_setup",
        timeout_sec: int | None = None,
    ) -> None:
        """ファイル配送 (`tar`) と `setup.sh` 実行を単一の SSH セッションへ統合して行う。

        Colab SSH ゲートウェイは同時 1 セッション制限 (HTTP 429) があり、
        `mkdir` / `scp` / `setup.sh` を別接続で連続実行すると切断回収待ちで失敗しやすいため統合する。

        Args:
            session_name: Colab セッション名。
            ssh_key_path: `ed25519` 秘密鍵パス。
            files: 配送するローカルファイル一覧（`setup.sh` を含む）。
            model_name: モデル名。
            drive_root: Driveルートフォルダ名。
            required_drive_assets: 必須モデル相対パス一覧。
            storage_mode: `"drive"` または `"hf"`。
            hf_assets: `storage_mode="hf"` 時の `(rel_path, url, min_bytes)` 一覧。
            remote_dir: VM側一時配置ディレクトリ。
            timeout_sec: 実行タイムアウト（秒）。省略時は `hf` で 1800、`drive` で 600。

        Raises:
            SetupDriveMissingError: Drive上の必須モデルが不在（終了コード 2）の場合。
            SetupComfyError: その他セットアップ失敗・タイムアウトの場合。
        """
        effective_timeout = timeout_sec if timeout_sec is not None else (1800 if storage_mode == "hf" else 600)
        tar_payload = _build_setup_tar_bytes(files, required_drive_assets, hf_assets=hf_assets)
        q_dir = shlex.quote(remote_dir)
        q_model = shlex.quote(model_name)
        q_drive = shlex.quote(drive_root)
        q_mode = shlex.quote(storage_mode)
        extra_args = f" --hf-assets-file {q_dir}/hf_assets.tsv" if storage_mode == "hf" else ""
        remote_cmd = (
            f"mkdir -p {q_dir} && "
            f"tar -xf - -C {q_dir} && "
            f"chmod +x {q_dir}/setup.sh && "
            f"bash {q_dir}/setup.sh "
            f"--model-name {q_model} "
            f"--drive-root {q_drive} "
            f"--storage-mode {q_mode} "
            f"--setup-dir {q_dir} "
            f"--assets-file {q_dir}/required_assets.txt{extra_args}"
        )
        try:
            proc = self._run_ssh_with_429_retry(
                lambda force: [
                    self._ssh_bin,
                    *build_ssh_options(session_name, ssh_key_path, force=force),
                    self._remote_host,
                    remote_cmd,
                ],
                timeout_sec=effective_timeout,
                input_bytes=tar_payload,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SetupComfyError(f"setup.sh 一括配送・実行が失敗・タイムアウトしました: {exc}") from exc

        stderr_text = self._decode_stderr(proc.stderr).strip()
        if proc.returncode == 2:
            raise SetupDriveMissingError(f"Drive必須モデル資産が不足しています: {stderr_text}")
        if proc.returncode != 0:
            raise SetupComfyError(f"setup.sh が失敗しました (code={proc.returncode}): {stderr_text}")

    def download_outputs(
        self,
        session_name: str,
        ssh_key_path: Path,
        *,
        local_output_dir: Path,
        remote_output_dir: str = "/content/ComfyUI/output",
        timeout_sec: int = 300,
    ) -> int:
        """VM 上の生成出力ディレクトリを単一 SSH `tar` ストリームでローカルへ安全に回収する。"""
        local_output_dir.mkdir(parents=True, exist_ok=True)
        q_remote = shlex.quote(remote_output_dir)
        remote_cmd = f"if [ -d {q_remote} ]; then tar -C {q_remote} -cf - .; fi"
        try:
            proc = self._run_ssh_with_429_retry(
                lambda force: [
                    self._ssh_bin,
                    *build_ssh_options(session_name, ssh_key_path, force=force),
                    self._remote_host,
                    remote_cmd,
                ],
                timeout_sec=timeout_sec,
                binary_output=True,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SetupComfyError(f"出力動画のSSH回収に失敗・タイムアウトしました: {exc}") from exc
        if proc.returncode != 0:
            stderr_text = self._decode_stderr(proc.stderr).strip()
            raise SetupComfyError(f"出力動画のSSH回収エラー (code={proc.returncode}): {stderr_text}")

        if not isinstance(proc.stdout, bytes):
            raise SetupComfyError("出力動画のSSH回収結果がバイナリではありません。")
        raw_tar = proc.stdout
        if not raw_tar:
            return 0

        extracted_count = 0
        resolved_root = local_output_dir.resolve()
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                target = (resolved_root / member.name).resolve()
                if resolved_root not in target.parents:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is not None:
                    data = extracted.read()
                    tmp_target = target.with_name(f"{target.name}.part")
                    tmp_target.write_bytes(data)
                    os.replace(tmp_target, target)
                    logger.info("出力回収: %s (%d bytes)", member.name, len(data))
                    extracted_count += 1
        return extracted_count


__all__ = [
    "ColabCliRunner",
    "OpenSshTransport",
    "SshTransport",
    "SubprocessColabCliRunner",
    "SubprocessTunnelHandle",
    "TunnelHandle",
    "build_ssh_options",
    "open_url_in_foreground",
    "parse_cu_usage",
    "parse_sessions",
    "send_desktop_notification",
]
