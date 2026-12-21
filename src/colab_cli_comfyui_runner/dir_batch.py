"""ローカル画像フォルダを自動走査してバッチJSONを生成し、そのまま実行するヘルパー（本実装）。"""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sys
from typing import Any

from colab_cli_comfyui_runner.errors import CcrBaseError, JobValidationError
from colab_cli_comfyui_runner.models import (
    HIGH_TIER_VM_PROFILES,
    SUPPORTED_SCHEMA_VERSION,
    BatchRunRequestDto,
    BatchSpec,
    parse_vm_profiles,
)
from colab_cli_comfyui_runner.pipeline import run_batch_pipeline

SUPPORTED_IMAGE_EXTENSIONS: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".webp")
_STEM_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_-]+")

DEFAULT_I2V_HIP_SWAY_PROMPT = (
    "For the target video, at 0.00 seconds, <Picture 1> is fully referenced as the opening frame.\n\n"
    "integrated_multimodal_description:\n"
    "[Shot 1] (00:00.000-00:10.000) Photorealistic cinematic live-action video with soft warm indoor lighting "
    "and a steady static camera. Starting seamlessly from <Picture 1>, the adult woman keeps her exact facial "
    "features, hairstyle, outfit, and background consistent throughout the clip. From 00:00.000 to 00:03.000, "
    "she eases into a slow, natural hip-sway dance, gently shifting her weight from side to side while rolling "
    "her shoulders softly and keeping calm eye contact. From 00:03.000 to 00:07.000, she flows smoothly into "
    "a continuous figure-eight hip-sway rhythm, alternating her knees and hips naturally as her hair and "
    "clothing move fluidly with the momentum, giving a relaxed subtle smile. From 00:07.000 to 00:10.000, "
    "she gradually softens her sway back to a poised front-facing stance, resting one hand lightly on her hip "
    "with natural blinking and steady breathing.\n\n"
    "overall_soundscape:\n"
    "Quiet indoor room ambience with subtle soft footsteps shifting on the floor, natural rhythmic clothing "
    "rustling during her hip-sway dance, and gentle steady breathing.\n\n"
    "non_diegetic_music:\n"
    "N/A"
)


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )


def discover_images(input_dir: Path, *, recursive: bool = False) -> list[Path]:
    """指定ディレクトリから対応拡張子の画像ファイルを決定論的順序で取得する。

    Args:
        input_dir: 走査対象のローカルディレクトリ。
        recursive: サブディレクトリも再帰走査する場合は True。

    Returns:
        ソート済み画像ファイルパス配列。

    Raises:
        JobValidationError: ディレクトリが存在しない、またはディレクトリでない場合。
    """
    if not input_dir.exists() or not input_dir.is_dir():
        raise JobValidationError(f"入力画像ディレクトリが存在しません: {input_dir}")
    iterator = input_dir.rglob("*") if recursive else input_dir.iterdir()
    images = [
        path.resolve() for path in iterator if path.is_file() and path.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS
    ]
    return sorted(images, key=lambda p: p.as_posix().lower())


def sanitize_job_id(relative_key: str, *, prefix: str = "img") -> str:
    """任意ファイル名（日本語・空白等を含む）を `BatchSpec` 規約準拠の一意 `job_id` へ変換する。

    Args:
        relative_key: 入力ディレクトリからの相対パス（拡張子除去推奨）。
        prefix: 生成 ID の接頭辞。

    Returns:
        `^[A-Za-z0-9_-]{1,64}$` に一致するジョブ ID。
    """
    digest = hashlib.sha1(relative_key.encode("utf-8")).hexdigest()[:8]
    cleaned_prefix = _STEM_SANITIZE_RE.sub("_", prefix).strip("_") or "img"
    cleaned_stem = _STEM_SANITIZE_RE.sub("_", relative_key).strip("_")
    max_stem_len = max(1, 64 - len(cleaned_prefix) - len(digest) - 2)
    trimmed_stem = cleaned_stem[:max_stem_len].rstrip("_")
    if trimmed_stem:
        return f"{cleaned_prefix}_{trimmed_stem}_{digest}"
    return f"{cleaned_prefix}_{digest}"


def build_batch_dict_from_dir(
    input_dir: Path,
    *,
    prompt: str = DEFAULT_I2V_HIP_SWAY_PROMPT,
    model_name: str = "minimax_h3",
    asset_key: str = "first_frame",
    batch_id: str | None = None,
    duration_sec: int = 10,
    width: int = 768,
    height: int = 1344,
    max_batch_duration_sec: int = 7200,
    min_required_cu: float = 5.0,
    recursive: bool = False,
) -> dict[str, Any]:
    """ディレクトリ内の画像を自動取得し、検証済み `BatchSpec` 辞書を生成する。

    Args:
        input_dir: 走査対象のローカル画像ディレクトリ。
        prompt: 全ジョブへ適用するプロンプト文字列。
        model_name: 実行対象モデルディレクトリ名。
        asset_key: `node_mappings` 上の入力画像キー（I2V は `first_frame`）。
        batch_id: バッチ ID（省略時は日時ベースで自動生成）。
        duration_sec: 動画尺（秒）。
        width: 既定幅（偶数）。
        height: 既定高さ（偶数）。
        max_batch_duration_sec: バッチ全体上限秒数。
        min_required_cu: 起動前最低 CU 残高。
        recursive: サブディレクトリも走査する場合は True。

    Returns:
        `BatchSpec.from_dict` で検証済みの辞書。

    Raises:
        JobValidationError: 画像が 0 件、またはバッチ定義が制約違反の場合。
    """
    resolved_dir = input_dir.resolve()
    images = discover_images(resolved_dir, recursive=recursive)
    if not images:
        raise JobValidationError(
            f"対象画像が見つかりません（対応拡張子: {', '.join(SUPPORTED_IMAGE_EXTENSIONS)}）: {resolved_dir}"
        )

    effective_batch_id = batch_id or f"auto_i2v_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    jobs: list[dict[str, Any]] = []
    for image_path in images:
        rel_without_ext = image_path.relative_to(resolved_dir).with_suffix("").as_posix()
        job_id = sanitize_job_id(rel_without_ext, prefix="i2v" if asset_key == "first_frame" else "job")
        jobs.append(
            {
                "job_id": job_id,
                "prompt": prompt,
                "width": width,
                "height": height,
                "duration_sec": duration_sec,
                "input_assets": {
                    asset_key: {
                        "source": "local",
                        "path": str(image_path),
                    }
                },
            }
        )

    batch_dict: dict[str, Any] = {
        "schema_version": SUPPORTED_SCHEMA_VERSION,
        "batch_id": effective_batch_id,
        "model_name": model_name,
        "max_batch_duration_sec": max_batch_duration_sec,
        "min_required_cu": min_required_cu,
        "jobs": jobs,
    }
    BatchSpec.from_dict(batch_dict)
    return batch_dict


def write_batch_json(batch_dict: dict[str, Any], output_path: Path) -> Path:
    """バッチ辞書を UTF-8 JSON ファイルへ書き出す。

    Args:
        batch_dict: 書き出すバッチ定義辞書。
        output_path: 出力先ファイルパス。

    Returns:
        解決済みの出力先パス。
    """
    resolved = output_path.resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(json.dumps(batch_dict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return resolved


def build_parser() -> argparse.ArgumentParser:
    """ディレクトリ自動実行 CLI の引数パーサを構築する。"""
    parser = argparse.ArgumentParser(
        prog="ccr-i2v-dir",
        description="ローカルフォルダ内の画像を自動取得してバッチJSONを生成し、動画生成を実行する",
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        default=Path(os.environ["CCR_INPUT_DIR"]) if os.environ.get("CCR_INPUT_DIR") else None,
        help="対象画像ディレクトリ（環境変数 CCR_INPUT_DIR も利用可）",
    )
    parser.add_argument(
        "--output-batch",
        type=Path,
        default=None,
        help="生成するバッチJSONの保存先（既定: <base-dir>/tmp_script/auto_i2v_batch.json）",
    )
    parser.add_argument(
        "--model-name",
        default="minimax_h3",
        help="実行モデル名（既定: minimax_h3）",
    )
    parser.add_argument(
        "--asset-key",
        default="first_frame",
        help="入力画像のマッピングキー（I2V: first_frame / Ref2VA: charprofile_sheet）",
    )
    parser.add_argument(
        "--batch-id",
        default=None,
        help="バッチID（省略時は日時ベースで自動生成）",
    )
    parser.add_argument(
        "--prompt",
        default=None,
        help="全ジョブに適用するプロンプト（省略時は既定の10秒腰ふりダンスI2V）",
    )
    parser.add_argument(
        "--prompt-file",
        type=Path,
        default=None,
        help="プロンプト本文を読み込むUTF-8テキストファイル",
    )
    parser.add_argument(
        "--duration-sec",
        type=int,
        default=10,
        help="動画尺（秒、既定: 10）",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=768,
        help="既定幅（偶数、既定: 768）",
    )
    parser.add_argument(
        "--height",
        type=int,
        default=1344,
        help="既定高さ（偶数、既定: 1344）",
    )
    parser.add_argument(
        "--max-batch-duration-sec",
        type=int,
        default=7200,
        help="バッチ全体の上限秒数（既定: 7200）",
    )
    parser.add_argument(
        "--min-required-cu",
        type=float,
        default=5.0,
        help="開始前の最低必要CU残高（既定: 5.0）",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="サブディレクトリ内の画像も再帰的に取得する",
    )
    parser.add_argument(
        "--generate-only",
        action="store_true",
        help="バッチJSONの生成のみ行い、パイプラインは起動しない",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="VMを起動せず事前検証のみ実行する",
    )
    parser.add_argument(
        "--local-port",
        type=int,
        default=8188,
        help="SSHポート転送のローカル側ポート番号（既定: 8188）",
    )
    parser.add_argument(
        "--session-prefix",
        default="ccr",
        help="Colabセッション名の接頭辞（既定: ccr）",
    )
    parser.add_argument(
        "--drive-root",
        default=os.environ.get("CCR_DRIVE_ROOT", "ComfyUI"),
        help="Google Drive MyDrive 配下のルートフォルダ名（既定: ComfyUI）",
    )
    parser.add_argument(
        "--ssh-key",
        type=Path,
        default=Path(os.environ["CCR_SSH_KEY_PATH"]) if os.environ.get("CCR_SSH_KEY_PATH") else None,
        help="ed25519 SSH秘密鍵のパス",
    )
    parser.add_argument(
        "--base-dir",
        type=Path,
        default=Path.cwd(),
        help="プロジェクトルートディレクトリ（既定: カレントディレクトリ）",
    )
    parser.add_argument(
        "--vm-profiles",
        default=None,
        help="試行するGPUプロファイル優先順（例: A100,G4,A100:hm）",
    )
    return parser


def _resolve_prompt(prompt: str | None, prompt_file: Path | None) -> str:
    if prompt is not None and prompt_file is not None:
        raise JobValidationError("--prompt と --prompt-file は同時に指定できません。")
    if prompt_file is not None:
        if not prompt_file.is_file():
            raise JobValidationError(f"プロンプトファイルが存在しません: {prompt_file}")
        content = prompt_file.read_text(encoding="utf-8").strip()
        if not content:
            raise JobValidationError(f"プロンプトファイルが空です: {prompt_file}")
        return content
    if prompt is not None:
        stripped = prompt.strip()
        if not stripped:
            raise JobValidationError("--prompt に空文字は指定できません。")
        return stripped
    return DEFAULT_I2V_HIP_SWAY_PROMPT


def main(argv: list[str] | None = None) -> int:
    """ディレクトリ走査・バッチJSON生成・実行パイプライン起動を一括で行う。"""
    _configure_logging()
    args = build_parser().parse_args(argv)
    logger = logging.getLogger(__name__)
    try:
        if args.input_dir is None:
            raise JobValidationError("--input-dir または環境変数 CCR_INPUT_DIR を指定してください。")
        base_dir = args.base_dir.resolve()
        output_batch = args.output_batch or (base_dir / "tmp_script" / "auto_i2v_batch.json")
        prompt = _resolve_prompt(args.prompt, args.prompt_file)
        batch_dict = build_batch_dict_from_dir(
            args.input_dir,
            prompt=prompt,
            model_name=args.model_name,
            asset_key=args.asset_key,
            batch_id=args.batch_id,
            duration_sec=args.duration_sec,
            width=args.width,
            height=args.height,
            max_batch_duration_sec=args.max_batch_duration_sec,
            min_required_cu=args.min_required_cu,
            recursive=args.recursive,
        )
        batch_path = write_batch_json(batch_dict, output_batch)
        logger.info("バッチJSONを生成しました (%d 件): %s", len(batch_dict["jobs"]), batch_path)

        if args.generate_only:
            payload = {
                "batch_id": batch_dict["batch_id"],
                "model_name": batch_dict["model_name"],
                "batch_path": str(batch_path),
                "job_count": len(batch_dict["jobs"]),
                "job_ids": [job["job_id"] for job in batch_dict["jobs"]],
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        vm_profiles = parse_vm_profiles(args.vm_profiles) if args.vm_profiles else HIGH_TIER_VM_PROFILES
        request = BatchRunRequestDto(
            batch_spec_path=batch_path,
            dry_run=args.dry_run,
            local_port=args.local_port,
            session_prefix=args.session_prefix,
            drive_root=args.drive_root,
            ssh_key_path=args.ssh_key,
            base_dir=base_dir,
            vm_profiles=vm_profiles,
        )
        summary = run_batch_pipeline(request)
    except CcrBaseError as exc:
        logger.error("[%s] %s", exc.error_code, exc)
        return 1

    print(json.dumps(asdict(summary), ensure_ascii=False, indent=2))
    return 0 if summary.final_status == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
