#!/usr/bin/env python3
"""任意のローカル動画アップスケールツール（`ffmpeg` Lanczos + 軽シャープ、追加依存なし）。

標準パイプラインとは独立したオプションツールです。元ファイルは変更せず、
既定で `<input_dir>/upscaled_<W>x<H>/` に拡大済み `.mp4` を出力します。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any

logger = logging.getLogger("colab_cli_comfyui_runner.upscale_videos")

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_CRF = 16
DEFAULT_PRESET = "medium"
DEFAULT_SHARPEN = "5:5:0.45:5:5:0.0"
DEFAULT_REALESRGAN_MODEL = "realesrgan-x4plus"
DEFAULT_REALESRGAN_SCALE = 2


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )


def _strip_path(raw: str) -> Path:
    return Path(raw.strip().strip('"').strip("'").strip()).expanduser().resolve()


def discover_videos(input_dir: Path, *, include_silent_duplicates: bool = False) -> list[Path]:
    """対象フォルダ直下の `.mp4` 一覧を返す（既定では `-audio.mp4` がある無音版を除外）。"""
    if not input_dir.is_dir():
        raise FileNotFoundError(f"入力フォルダが見つかりません: {input_dir}")
    all_mp4 = sorted(p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() == ".mp4")
    if include_silent_duplicates:
        return all_mp4
    audio_stems = {p.stem.removesuffix("-audio") for p in all_mp4 if p.stem.endswith("-audio")}
    return [p for p in all_mp4 if p.stem.endswith("-audio") or p.stem not in audio_stems]


def build_ffmpeg_upscale_cmd(
    src: Path,
    dst: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    crf: int = DEFAULT_CRF,
    preset: str = DEFAULT_PRESET,
    sharpen: str = DEFAULT_SHARPEN,
) -> list[str]:
    """Lanczos 拡大＋軽シャープ・音声無劣化コピーの `ffmpeg` コマンドを生成する。"""
    vf_parts = [f"scale={width}:{height}:flags=lanczos"]
    if sharpen.strip():
        vf_parts.append(f"unsharp={sharpen.strip()}")
    vf = ",".join(vf_parts)
    return [
        ffmpeg_bin,
        "-y",
        "-i",
        str(src),
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        str(dst),
    ]


def build_realesrgan_cmds(
    src: Path,
    frames_in: Path,
    frames_out: Path,
    dst: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    realesrgan_bin: str = "realesrgan-ncnn-vulkan",
    model_name: str = DEFAULT_REALESRGAN_MODEL,
    scale: int = DEFAULT_REALESRGAN_SCALE,
    fps: str = "24",
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    crf: int = DEFAULT_CRF,
    preset: str = DEFAULT_PRESET,
) -> tuple[list[str], list[str], list[str]]:
    """フレーム抽出・Real-ESRGAN Vulkan 拡大・音声付き再エンコードの 3 コマンドを生成する。"""
    extract_cmd = [ffmpeg_bin, "-y", "-i", str(src), "-qscale:v", "1", str(frames_in / "%06d.png")]
    esrgan_cmd = [
        realesrgan_bin,
        "-i",
        str(frames_in),
        "-o",
        str(frames_out),
        "-n",
        model_name,
        "-s",
        str(scale),
        "-f",
        "png",
    ]
    encode_cmd = [
        ffmpeg_bin,
        "-y",
        "-framerate",
        fps,
        "-i",
        str(frames_out / "%06d.png"),
        "-i",
        str(src),
        "-map",
        "0:v:0",
        "-map",
        "1:a?",
        "-vf",
        f"scale={width}:{height}:flags=lanczos",
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        "-shortest",
        "-movflags",
        "+faststart",
        str(dst),
    ]
    return extract_cmd, esrgan_cmd, encode_cmd


def _probe_fps(src: Path, *, ffprobe_bin: str | None) -> str:
    if not ffprobe_bin:
        return "24"
    proc = subprocess.run(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=r_frame_rate",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(src),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    raw = proc.stdout.strip()
    return raw if raw and proc.returncode == 0 else "24"


def upscale_video_file(
    src: Path,
    dst: Path,
    *,
    ffmpeg_bin: str,
    engine: str = "ffmpeg",
    realesrgan_bin: str | None = None,
    realesrgan_model: str = DEFAULT_REALESRGAN_MODEL,
    realesrgan_scale: int = DEFAULT_REALESRGAN_SCALE,
    ffprobe_bin: str | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    crf: int = DEFAULT_CRF,
    preset: str = DEFAULT_PRESET,
    sharpen: str = DEFAULT_SHARPEN,
    overwrite: bool = False,
) -> dict[str, Any]:
    """単一 `.mp4` を一時ファイル経由で原子的にアップスケールする。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_file() and not overwrite:
        logger.info("[SKIP] 既存ファイルあり: %s", dst.name)
        return {"src": src.name, "dst": str(dst), "status": "skipped", "bytes": dst.stat().st_size}

    tmp_dst = dst.with_name(f"{dst.stem}.part.mp4")
    logger.info("[UPSCALE:%s] %s -> %s (%dx%d)", engine, src.name, dst.name, width, height)

    if engine == "realesrgan":
        if not realesrgan_bin:
            raise RuntimeError("realesrgan-ncnn-vulkan が見つかりません。--realesrgan-bin で指定してください。")
        fps = _probe_fps(src, ffprobe_bin=ffprobe_bin)
        with tempfile.TemporaryDirectory(prefix="ccr_esrgan_") as tmp_dir:
            frames_in = Path(tmp_dir) / "in"
            frames_out = Path(tmp_dir) / "out"
            frames_in.mkdir()
            frames_out.mkdir()
            extract_cmd, esrgan_cmd, encode_cmd = build_realesrgan_cmds(
                src,
                frames_in,
                frames_out,
                tmp_dst,
                ffmpeg_bin=ffmpeg_bin,
                realesrgan_bin=realesrgan_bin,
                model_name=realesrgan_model,
                scale=realesrgan_scale,
                fps=fps,
                width=width,
                height=height,
                crf=crf,
                preset=preset,
            )
            for label, step_cmd in (("extract", extract_cmd), ("realesrgan", esrgan_cmd), ("encode", encode_cmd)):
                proc = subprocess.run(
                    step_cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                if proc.returncode != 0:
                    if tmp_dst.exists():
                        tmp_dst.unlink(missing_ok=True)
                    raise RuntimeError(f"{label} 失敗 ({src.name}, code={proc.returncode}): {proc.stderr[-500:]}")
    else:
        cmd = build_ffmpeg_upscale_cmd(
            src,
            tmp_dst,
            ffmpeg_bin=ffmpeg_bin,
            width=width,
            height=height,
            crf=crf,
            preset=preset,
            sharpen=sharpen,
        )
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            if tmp_dst.exists():
                tmp_dst.unlink(missing_ok=True)
            raise RuntimeError(f"ffmpeg 失敗 ({src.name}, code={proc.returncode}): {proc.stderr[-500:]}")

    os.replace(tmp_dst, dst)
    out_bytes = dst.stat().st_size
    logger.info("[OK] %s (%d bytes -> %d bytes)", dst.name, src.stat().st_size, out_bytes)
    return {
        "src": src.name,
        "dst": str(dst),
        "engine": engine,
        "status": "succeeded",
        "src_bytes": src.stat().st_size,
        "bytes": out_bytes,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="upscale_videos",
        description="ローカル .mp4 を一括で指定解像度 (既定 1080x1920) へ拡大する任意ツール",
    )
    parser.add_argument("--input-dir", required=True, help="対象 .mp4 が入ったフォルダパス")
    parser.add_argument("--output-dir", default=None, help="出力先フォルダ (既定: <input_dir>/upscaled_<W>x<H>)")
    parser.add_argument(
        "--engine",
        choices=("ffmpeg", "realesrgan"),
        default="ffmpeg",
        help="拡大エンジン (ffmpeg: 高速Lanczos+軽シャープ / realesrgan: AI復元)",
    )
    parser.add_argument(
        "--realesrgan-bin",
        default=None,
        help="realesrgan-ncnn-vulkan 実行ファイルのパス (省略時は PATH から検索)",
    )
    parser.add_argument(
        "--realesrgan-model",
        default=DEFAULT_REALESRGAN_MODEL,
        help="Real-ESRGAN モデル名 (例: realesrgan-x4plus / realesrgan-x4plus-anime)",
    )
    parser.add_argument("--scale", type=int, default=DEFAULT_REALESRGAN_SCALE, help="Real-ESRGAN 倍率 (既定: 2)")
    parser.add_argument("--width", type=int, default=DEFAULT_WIDTH, help="出力幅 (既定: 1080)")
    parser.add_argument("--height", type=int, default=DEFAULT_HEIGHT, help="出力高さ (既定: 1920)")
    parser.add_argument("--crf", type=int, default=DEFAULT_CRF, help="x264 CRF 画質値 (既定: 16)")
    parser.add_argument("--preset", default=DEFAULT_PRESET, help="x264 preset (既定: medium)")
    parser.add_argument("--sharpen", default=DEFAULT_SHARPEN, help="ffmpeg unsharp 引数 (空で無効)")
    parser.add_argument(
        "--include-silent-duplicates",
        action="store_true",
        help="-audio.mp4 と同名の無音版も処理する",
    )
    parser.add_argument("--overwrite", action="store_true", help="既存の出力ファイルを上書きする")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    args = build_parser().parse_args(argv)
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        logger.error("ffmpeg が PATH に見つかりません。")
        return 1
    ffprobe_bin = shutil.which("ffprobe")
    realesrgan_bin: str | None = None
    if args.engine == "realesrgan":
        realesrgan_bin = (
            str(_strip_path(args.realesrgan_bin)) if args.realesrgan_bin else shutil.which("realesrgan-ncnn-vulkan")
        )
        if not realesrgan_bin:
            logger.error(
                "realesrgan-ncnn-vulkan が見つかりません。PATH に配置するか --realesrgan-bin で指定してください。"
            )
            return 1

    input_dir = _strip_path(args.input_dir)
    suffix = (
        f"upscaled_{args.engine}_{args.width}x{args.height}"
        if args.engine == "realesrgan"
        else f"upscaled_{args.width}x{args.height}"
    )
    output_dir = _strip_path(args.output_dir) if args.output_dir else input_dir / suffix
    videos = discover_videos(input_dir, include_silent_duplicates=args.include_silent_duplicates)
    if not videos:
        logger.warning("対象の .mp4 が見つかりません: %s", input_dir)
        print(json.dumps({"input_dir": str(input_dir), "output_dir": str(output_dir), "results": []}, indent=2))
        return 0

    results: list[dict[str, Any]] = []
    for src in videos:
        dst = output_dir / src.name
        results.append(
            upscale_video_file(
                src,
                dst,
                ffmpeg_bin=ffmpeg_bin,
                engine=args.engine,
                realesrgan_bin=realesrgan_bin,
                realesrgan_model=args.realesrgan_model,
                realesrgan_scale=args.scale,
                ffprobe_bin=ffprobe_bin,
                width=args.width,
                height=args.height,
                crf=args.crf,
                preset=args.preset,
                sharpen=args.sharpen,
                overwrite=args.overwrite,
            )
        )
    print(
        json.dumps(
            {
                "input_dir": str(input_dir),
                "output_dir": str(output_dir),
                "engine": args.engine,
                "width": args.width,
                "height": args.height,
                "succeeded_count": sum(1 for r in results if r["status"] == "succeeded"),
                "skipped_count": sum(1 for r in results if r["status"] == "skipped"),
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
