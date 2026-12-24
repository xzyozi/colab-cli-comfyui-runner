"""SubprocessColabCliRunner および OpenSshTransport の単体テスト。"""

from __future__ import annotations

import io
from pathlib import Path
import subprocess
from typing import Any

import pytest

from colab_cli_comfyui_runner.colab_cli import OpenSshTransport, SubprocessColabCliRunner, _is_local_port_open
from colab_cli_comfyui_runner.errors import (
    PreflightCuError,
    SetupComfyError,
    SetupDriveMissingError,
    VmProvisionError,
)


def _completed(
    args: list[str], returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


class _FakeDrivemountPopen:
    def __init__(self, *, returncode: int = 0, output: str = "Mounted at /content/drive\n") -> None:
        self.returncode = returncode
        self.stdout = io.BytesIO(output.encode("utf-8"))
        self.killed = False

    def wait(self, timeout: int | None = None) -> int:
        _ = timeout
        return self.returncode

    def kill(self) -> None:
        self.killed = True


def test_subprocess_colab_cli_runner_success_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """SubprocessColabCliRunner の全CLIサブコマンド成功・異常系を検証する。"""
    recorded: list[tuple[list[str], dict[str, Any]]] = []
    opened_urls: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append((cmd, kwargs))
        if cmd[1] == "usage":
            return _completed(cmd, stdout="Remaining: 123.5 CU")
        if cmd[1] == "sessions":
            return _completed(cmd, stdout='["ccr-1"]')
        return _completed(cmd)

    def _fake_popen(cmd: list[str], **kwargs: Any) -> _FakeDrivemountPopen:
        recorded.append((cmd, kwargs))
        return _FakeDrivemountPopen(
            output=(
                "[colab] REQUIRED: Google Drive Authorization needed.\n"
                "https://accounts.google.com/o/oauth2/v2/auth?client_id=test&state=ok\n"
                "Press Enter after you have granted access... \n"
            )
        )

    def _record_open(url: str) -> bool:
        opened_urls.append(url)
        return True

    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.run", _fake_run)
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.Popen", _fake_popen)
    focus_calls: list[int] = []
    notifications: list[tuple[str, str]] = []

    def _record_focus() -> bool:
        focus_calls.append(1)
        return True

    def _record_notify(title: str, message: str) -> bool:
        notifications.append((title, message))
        return True

    runner = SubprocessColabCliRunner(
        url_opener=_record_open,
        window_focuser=_record_focus,
        notifier=_record_notify,
    )

    assert runner.get_usage() == 123.5
    assert runner.list_sessions() == {"ccr-1"}
    runner.new_session("ccr-1", gpu="A100", high_mem=True)
    runner.drivemount("ccr-1")
    runner.stop_session("ccr-1")

    assert recorded[2][0] == ["colab", "new", "-s", "ccr-1", "--gpu", "A100", "--high-mem"]
    assert recorded[2][1]["capture_output"] is True
    assert recorded[3][0] == ["colab", "drivemount", "-s", "ccr-1"]
    assert recorded[3][1]["stdout"] is subprocess.PIPE
    assert opened_urls == ["https://accounts.google.com/o/oauth2/v2/auth?client_id=test&state=ok"]
    assert recorded[4][0] == ["colab", "stop", "-s", "ccr-1"]

    # 非ゼロ終了コード時の例外種別確認
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli._DRIVEMOUNT_RETRY_DELAY_SEC", 0.0)
    monkeypatch.setattr(
        "colab_cli_comfyui_runner.colab_cli.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            args=cmd,
            returncode=1,
            stdout="",
            stderr="boom",
        ),
    )
    monkeypatch.setattr(
        "colab_cli_comfyui_runner.colab_cli.subprocess.Popen",
        lambda _cmd, **_kw: _FakeDrivemountPopen(returncode=1, output="Connection was lost.\n"),
    )
    with pytest.raises(PreflightCuError):
        runner.get_usage()
    with pytest.raises(VmProvisionError):
        runner.list_sessions()
    with pytest.raises(VmProvisionError):
        runner.new_session("ccr-1")
    with pytest.raises(VmProvisionError):
        runner.drivemount("ccr-1")
    with pytest.raises(VmProvisionError):
        runner.stop_session("ccr-1")

    # google-colab-cli 本体がブラウザ起動済みの場合は二重で開かないこと
    opened_urls.clear()
    monkeypatch.setattr(
        "colab_cli_comfyui_runner.colab_cli.subprocess.Popen",
        lambda _cmd, **_kw: _FakeDrivemountPopen(
            output=(
                "[colab] REQUIRED: Google Drive Authorization needed.\n"
                "https://accounts.google.com/o/oauth2/v2/auth?client_id=test&state=dup\n"
                "[colab] Opened the authorization page in your default browser.\n"
                "Press Enter after you have granted access... \n"
            )
        ),
    )
    runner.drivemount("ccr-1")
    assert opened_urls == []
    assert len(focus_calls) == 1
    assert any("認証" in title for title, _ in notifications)

    # returncode=0 でも ANSI カラー付き ValueError: mount failed 出力時は失敗検知して再試行すること
    ansi_attempts = {"count": 0}

    def _ansi_fail_then_ok(_cmd: list[str], **_kw: Any) -> _FakeDrivemountPopen:
        ansi_attempts["count"] += 1
        if ansi_attempts["count"] == 1:
            return _FakeDrivemountPopen(
                returncode=0,
                output="\x1b[0;31mValueError\x1b[0m\x1b[0;34m: mount failed\x1b[0m\n",
            )
        return _FakeDrivemountPopen(returncode=0, output="Mounted at /content/drive\n")

    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.Popen", _ansi_fail_then_ok)
    runner.drivemount("ccr-1")
    assert ansi_attempts["count"] == 2

    # returncode=0 でも mount failed 出力時は失敗扱いになること
    monkeypatch.setattr(
        "colab_cli_comfyui_runner.colab_cli.subprocess.Popen",
        lambda _cmd, **_kw: _FakeDrivemountPopen(returncode=0, output="ValueError: mount failed\n"),
    )
    with pytest.raises(VmProvisionError, match="mount failed"):
        runner.drivemount("ccr-1")

    # drivemount 1回目失敗 -> 2回目成功時のリトライ確認
    dm_attempts = {"count": 0}

    def _flaky_drivemount(_cmd: list[str], **_kw: Any) -> _FakeDrivemountPopen:
        dm_attempts["count"] += 1
        code = 1 if dm_attempts["count"] == 1 else 0
        return _FakeDrivemountPopen(returncode=code)

    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.Popen", _flaky_drivemount)
    runner.drivemount("ccr-1")
    assert dm_attempts["count"] == 2

    # TimeoutExpired 時の例外変換確認
    def _timeout(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, timeout=5)

    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.run", _timeout)
    with pytest.raises(PreflightCuError):
        runner.get_usage()
    with pytest.raises(VmProvisionError):
        runner.new_session("ccr-1")


def test_open_url_in_foreground_uses_chromium_new_window_and_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    """`open_url_in_foreground` が Chrome/Edge `--new-window` とフォールバックを正しく呼ぶこと。"""
    from colab_cli_comfyui_runner.colab_cli import open_url_in_foreground

    popen_calls: list[list[str]] = []

    def _fake_popen(cmd: list[str], **_kw: Any) -> object:
        popen_calls.append(cmd)
        return object()

    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli._find_chromium_executable", lambda: "chrome.exe")
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.Popen", _fake_popen)
    assert open_url_in_foreground("https://accounts.google.com/o/oauth2/v2/auth?x=1") is True
    assert popen_calls == [["chrome.exe", "--new-window", "https://accounts.google.com/o/oauth2/v2/auth?x=1"]]

    # Chromium 未検出時は webbrowser へフォールバックすること
    wb_calls: list[tuple[str, int, bool]] = []

    def _record_wb(url: str, new: int = 0, autoraise: bool = True) -> bool:
        wb_calls.append((url, new, autoraise))
        return True

    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli._find_chromium_executable", lambda: None)
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.os", object())
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.webbrowser.open", _record_wb)
    assert open_url_in_foreground("https://example.com/auth") is True
    assert wb_calls == [("https://example.com/auth", 2, True)]


class _FakePopen:
    def __init__(
        self,
        *,
        exit_code: int | None = None,
        wait_timeout_once: bool = False,
        stderr_text: str = "tunnel failed",
    ) -> None:
        self.returncode = exit_code
        self._wait_timeout_once = wait_timeout_once
        self.terminated = False
        self.killed = False
        self.stderr = io.StringIO(stderr_text)

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: int | None = None) -> int:
        if self._wait_timeout_once:
            self._wait_timeout_once = False
            raise subprocess.TimeoutExpired(["ssh"], timeout=timeout or 5)
        self.returncode = 0
        return 0


def test_open_ssh_transport_tunnel_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """OpenSshTransport.start_tunnel の開通成功・タイムアウト・異常終了を検証する。"""
    key = tmp_path / "id_ed25519"
    key.write_text("KEY", encoding="utf-8")
    transport = OpenSshTransport()

    # 正常開通 + terminate タイムアウト時の kill フォールバック
    popen_ok = _FakePopen(exit_code=None, wait_timeout_once=True)
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.Popen", lambda *_a, **_kw: popen_ok)
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli._is_local_port_open", lambda _p: True)

    handle = transport.start_tunnel("ccr-1", key, local_port=18188, timeout_sec=5)
    handle.close()
    assert popen_ok.terminated is True
    assert popen_ok.killed is True

    # プロセス早期終了時
    popen_dead = _FakePopen(exit_code=255)
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.Popen", lambda *_a, **_kw: popen_dead)
    with pytest.raises(VmProvisionError, match="異常終了"):
        transport.start_tunnel("ccr-1", key, timeout_sec=5)

    # ポート開通タイムアウト時
    popen_hang = _FakePopen(exit_code=None)
    ticks = iter([0.0, 0.1, 10.0])
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.Popen", lambda *_a, **_kw: popen_hang)
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli._is_local_port_open", lambda _p: False)
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.time.monotonic", lambda: next(ticks, 10.0))
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.time.sleep", lambda _s: None)
    with pytest.raises(VmProvisionError, match="疎通しませんでした"):
        transport.start_tunnel("ccr-1", key, timeout_sec=5)
    assert popen_hang.terminated is True


def test_open_ssh_transport_deliver_and_remote_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """deliver_files と run_remote_setup の成功・exit code 2 (Drive欠落)・その他エラーを検証する。"""
    key = tmp_path / "id_ed25519"
    key.write_text("KEY", encoding="utf-8")
    setup_sh = tmp_path / "setup.sh"
    setup_sh.write_text("#!/bin/bash\n", encoding="utf-8")
    transport = OpenSshTransport()

    # 空ファイル配列は即リターン
    transport.deliver_files("ccr-1", key, [])

    recorded: list[list[str]] = []
    recorded_kwargs: list[dict[str, Any]] = []

    def _run_ok(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        recorded.append(cmd)
        recorded_kwargs.append(kwargs)
        return _completed(cmd, returncode=0)

    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.run", _run_ok)
    transport.deliver_files("ccr-1", key, [setup_sh])
    assert Path(recorded[0][0]).stem == "ssh"
    assert recorded[0][-2] == "root@colab"
    assert Path(recorded[1][0]).stem == "scp"
    assert any(part.startswith("root@colab:") for part in recorded[1])
    assert any("ProxyCommand=colab ssh --proxy-mode -s ccr-1" in part for part in recorded[1])

    transport.run_remote_setup(
        "ccr-1",
        key,
        model_name="minimax_h3",
        drive_root="ComfyUI",
        required_drive_assets=["models/diffusion_models/a.safetensors"],
    )
    setup_input = recorded_kwargs[2]["input"]
    assert isinstance(setup_input, bytes)
    assert b"\r" not in setup_input
    assert setup_input == b"models/diffusion_models/a.safetensors\n"

    # exit code 2 -> SetupDriveMissingError (bytes stderr でも変換できること)
    monkeypatch.setattr(
        "colab_cli_comfyui_runner.colab_cli.subprocess.run",
        lambda cmd, **_kw: subprocess.CompletedProcess(args=cmd, returncode=2, stdout=b"", stderr=b"missing asset"),
    )
    with pytest.raises(SetupDriveMissingError):
        transport.run_remote_setup(
            "ccr-1",
            key,
            model_name="minimax_h3",
            drive_root="ComfyUI",
            required_drive_assets=["models/a.safetensors"],
        )

    # exit code 1 -> SetupComfyError
    monkeypatch.setattr(
        "colab_cli_comfyui_runner.colab_cli.subprocess.run",
        lambda cmd, **_kw: _completed(cmd, returncode=1, stderr="pip failed"),
    )
    with pytest.raises(SetupComfyError):
        transport.run_remote_setup(
            "ccr-1",
            key,
            model_name="minimax_h3",
            drive_root="ComfyUI",
            required_drive_assets=["models/a.safetensors"],
        )
    with pytest.raises(SetupComfyError):
        transport.deliver_files("ccr-1", key, [setup_sh])


def test_is_local_port_open_closed_port() -> None:
    """未開放ポートに対して False を返すこと。"""
    assert _is_local_port_open(59999) is False


def test_open_ssh_transport_retries_on_429(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP 429 (Already-active SSH session) 発生時は待機後に `--force` 付きでリトライすること。"""
    key = tmp_path / "id_ed25519"
    key.write_text("KEY", encoding="utf-8")
    transport = OpenSshTransport()
    sleeps: list[float] = []
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.time.sleep", lambda s: sleeps.append(s))

    popens = [
        _FakePopen(exit_code=255, stderr_text="[colab] Already-active SSH session (HTTP 429)"),
        _FakePopen(exit_code=None),
    ]
    recorded_cmds: list[list[str]] = []

    def _fake_popen(cmd: list[str], **_kw: Any) -> _FakePopen:
        recorded_cmds.append(cmd)
        return popens.pop(0)

    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.Popen", _fake_popen)
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli._is_local_port_open", lambda _p: True)

    handle = transport.start_tunnel("ccr-1", key, timeout_sec=5)
    handle.close()
    assert len(sleeps) == 1
    assert popens == []
    assert not any("--force" in arg for arg in recorded_cmds[0])
    assert any("ProxyCommand=colab ssh --proxy-mode --force -s ccr-1" in arg for arg in recorded_cmds[1])


def test_open_ssh_transport_deliver_and_run_setup_single_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """deliver_and_run_setup が単一 SSH 接続 + tar 展開で完結し、429 時は段階待機リトライすること。"""
    import tarfile

    key = tmp_path / "id_ed25519"
    key.write_text("KEY", encoding="utf-8")
    setup_sh = tmp_path / "setup.sh"
    setup_sh.write_text("#!/bin/bash\necho ok\n", encoding="utf-8")
    nodes_txt = tmp_path / "nodes.txt"
    nodes_txt.write_text("https://example.com/node.git\n", encoding="utf-8")
    transport = OpenSshTransport()

    calls: list[tuple[list[str], bytes]] = []
    sleeps: list[float] = []
    results = [
        subprocess.CompletedProcess(
            args=["ssh"],
            returncode=255,
            stdout=b"",
            stderr=b"[colab] Already-active SSH session (HTTP 429)",
        ),
        subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout=b"ok", stderr=b""),
    ]

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        calls.append((cmd, kwargs["input"]))
        return results.pop(0)

    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.run", _fake_run)
    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.time.sleep", lambda s: sleeps.append(s))

    transport.deliver_and_run_setup(
        "ccr-1",
        key,
        files=[setup_sh, nodes_txt],
        model_name="minimax_h3",
        drive_root="ComfyUI",
        required_drive_assets=["models/diffusion_models/a.safetensors"],
    )

    assert len(calls) == 2
    assert sleeps == [5.0]
    assert Path(calls[0][0][0]).stem == "ssh"
    assert not any("--force" in arg for arg in calls[0][0])
    assert any("ProxyCommand=colab ssh --proxy-mode --force -s ccr-1" in arg for arg in calls[1][0])
    assert "tar -xf - -C /tmp/ccr_setup" in calls[0][0][-1]

    with tarfile.open(fileobj=io.BytesIO(calls[0][1]), mode="r:") as tf:
        members: dict[str, bytes] = {}
        for m in tf.getmembers():
            extracted = tf.extractfile(m)
            if extracted is not None:
                members[m.name] = extracted.read()
    assert members["setup.sh"] == b"#!/bin/bash\necho ok\n"
    assert members["nodes.txt"] == b"https://example.com/node.git\n"
    assert members["required_assets.txt"] == b"models/diffusion_models/a.safetensors\n"

    # exit code 2 -> SetupDriveMissingError
    monkeypatch.setattr(
        "colab_cli_comfyui_runner.colab_cli.subprocess.run",
        lambda cmd, **_kw: subprocess.CompletedProcess(args=cmd, returncode=2, stdout=b"", stderr=b"missing"),
    )
    with pytest.raises(SetupDriveMissingError):
        transport.deliver_and_run_setup(
            "ccr-1",
            key,
            files=[setup_sh],
            model_name="minimax_h3",
            drive_root="ComfyUI",
            required_drive_assets=["models/a.safetensors"],
        )


def test_open_ssh_transport_hf_mode_and_download_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """HFモードの tar 配送・コマンド引数と、出力 tar 回収（パストラバーサル拒否）を検証する。"""
    import io
    import tarfile

    key = tmp_path / "id_ed25519"
    key.write_text("KEY", encoding="utf-8")
    setup_sh = tmp_path / "setup.sh"
    setup_sh.write_text("#!/bin/bash\n", encoding="utf-8")
    transport = OpenSshTransport()

    sent: list[tuple[list[str], bytes]] = []

    def _run_hf(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        sent.append((cmd, kwargs.get("input") or b""))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.run", _run_hf)
    transport.deliver_and_run_setup(
        "ccr-hf",
        key,
        files=[setup_sh],
        model_name="minimax_h3",
        drive_root="ComfyUI",
        required_drive_assets=["models/a.safetensors"],
        storage_mode="hf",
        hf_assets=[("models/a.safetensors", "https://huggingface.co/org/repo/resolve/main/a.safetensors", 1024)],
    )
    assert "--storage-mode hf" in sent[0][0][-1]
    assert "--hf-assets-file /tmp/ccr_setup/hf_assets.tsv" in sent[0][0][-1]
    with tarfile.open(fileobj=io.BytesIO(sent[0][1]), mode="r:") as tf:
        hf_member = tf.extractfile("hf_assets.tsv")
        assert hf_member is not None
        assert hf_member.read() == (
            b"models/a.safetensors\thttps://huggingface.co/org/repo/resolve/main/a.safetensors\t1024\n"
        )

    # download_outputs: バイナリモード (text未指定) で非UTF-8バイト列を完全保持し ../evil.mp4 は拒否すること
    ok_bytes = b"\x00\x00\x00\x18ftypmp42\x80\xff\xfe\x00\r\nVIDEO"
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as tf:
        ok_info = tarfile.TarInfo(name="sub/out.mp4")
        ok_info.size = len(ok_bytes)
        tf.addfile(ok_info, io.BytesIO(ok_bytes))
        bad_bytes = b"BAD"
        bad_info = tarfile.TarInfo(name="../evil.mp4")
        bad_info.size = len(bad_bytes)
        tf.addfile(bad_info, io.BytesIO(bad_bytes))

    dl_kwargs: list[dict[str, Any]] = []

    def _run_dl(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        dl_kwargs.append(kwargs)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=tar_buf.getvalue(), stderr=b"")

    monkeypatch.setattr("colab_cli_comfyui_runner.colab_cli.subprocess.run", _run_dl)
    out_dir = tmp_path / "outputs"
    count = transport.download_outputs("ccr-hf", key, local_output_dir=out_dir)
    assert count == 1
    assert not dl_kwargs[0].get("text")
    assert "encoding" not in dl_kwargs[0]
    assert (out_dir / "sub" / "out.mp4").read_bytes() == ok_bytes
    assert not (tmp_path / "evil.mp4").exists()
