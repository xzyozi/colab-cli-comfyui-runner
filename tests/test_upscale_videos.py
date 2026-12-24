"""任意ツール scripts/upscale_videos.py の単体テスト。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "upscale_videos.py"
_SPEC = importlib.util.spec_from_file_location("upscale_videos", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
upscale_videos = importlib.util.module_from_spec(_SPEC)
sys.modules["upscale_videos"] = upscale_videos
_SPEC.loader.exec_module(upscale_videos)


def test_discover_videos_skips_silent_duplicates(tmp_path: Path) -> None:
    (tmp_path / "clip1_00001.mp4").write_bytes(b"a")
    (tmp_path / "clip1_00001-audio.mp4").write_bytes(b"b")
    (tmp_path / "clip2_00001.mp4").write_bytes(b"c")

    default_list = upscale_videos.discover_videos(tmp_path)
    assert [p.name for p in default_list] == ["clip1_00001-audio.mp4", "clip2_00001.mp4"]

    all_list = upscale_videos.discover_videos(tmp_path, include_silent_duplicates=True)
    assert len(all_list) == 3


def test_build_ffmpeg_upscale_cmd_and_atomic_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "in.mp4"
    src.write_bytes(b"SRC")
    dst = tmp_path / "out" / "in.mp4"

    cmd = upscale_videos.build_ffmpeg_upscale_cmd(src, dst, width=1080, height=1920, crf=16)
    assert "scale=1080:1920:flags=lanczos,unsharp=5:5:0.45:5:5:0.0" in cmd
    assert "copy" in cmd

    def _fake_run(run_cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        Path(run_cmd[-1]).write_bytes(b"UPSCALED")
        return subprocess.CompletedProcess(args=run_cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(upscale_videos.subprocess, "run", _fake_run)
    res = upscale_videos.upscale_video_file(src, dst, ffmpeg_bin="ffmpeg")
    assert res["status"] == "succeeded"
    assert dst.read_bytes() == b"UPSCALED"

    skip_res = upscale_videos.upscale_video_file(src, dst, ffmpeg_bin="ffmpeg")
    assert skip_res["status"] == "skipped"


def test_build_realesrgan_cmds_and_missing_binary(tmp_path: Path) -> None:
    src = tmp_path / "in.mp4"
    src.write_bytes(b"SRC")
    frames_in = tmp_path / "in_f"
    frames_out = tmp_path / "out_f"
    dst = tmp_path / "out.mp4"

    ext_cmd, esr_cmd, enc_cmd = upscale_videos.build_realesrgan_cmds(
        src,
        frames_in,
        frames_out,
        dst,
        model_name="realesrgan-x4plus-anime",
        scale=2,
        fps="24/1",
    )
    assert ext_cmd[0] == "ffmpeg"
    assert esr_cmd[0] == "realesrgan-ncnn-vulkan"
    assert "realesrgan-x4plus-anime" in esr_cmd
    assert "24/1" in enc_cmd
    assert "scale=1080:1920:flags=lanczos" in enc_cmd

    with pytest.raises(RuntimeError, match="realesrgan-ncnn-vulkan"):
        upscale_videos.upscale_video_file(
            src,
            dst,
            ffmpeg_bin="ffmpeg",
            engine="realesrgan",
            realesrgan_bin=None,
        )
