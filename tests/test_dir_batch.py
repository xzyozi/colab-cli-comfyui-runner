"""`dir_batch`（ローカルフォルダ自動走査→バッチJSON生成・実行）の単体テスト。"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

import pytest

from colab_cli_comfyui_runner import dir_batch
from colab_cli_comfyui_runner.errors import JobValidationError
from colab_cli_comfyui_runner.models import BatchSummaryDto


def test_discover_images_filters_sorts_and_recursive(tmp_path: Path) -> None:
    (tmp_path / "b.PNG").write_bytes(b"img")
    (tmp_path / "a.jpg").write_bytes(b"img")
    (tmp_path / "ignore.txt").write_text("x", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "c.webp").write_bytes(b"img")

    non_recursive = dir_batch.discover_images(tmp_path, recursive=False)
    assert [p.name for p in non_recursive] == ["a.jpg", "b.PNG"]

    recursive = dir_batch.discover_images(tmp_path, recursive=True)
    assert [p.name for p in recursive] == ["a.jpg", "b.PNG", "c.webp"]


def test_discover_images_missing_dir_raises(tmp_path: Path) -> None:
    with pytest.raises(JobValidationError):
        dir_batch.discover_images(tmp_path / "missing")


def test_sanitize_job_id_unique_and_valid() -> None:
    pattern = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
    id_jp_1 = dir_batch.sanitize_job_id("画像テスト一")
    id_jp_2 = dir_batch.sanitize_job_id("画像テスト二")
    id_long = dir_batch.sanitize_job_id("a" * 120)

    assert pattern.match(id_jp_1)
    assert pattern.match(id_jp_2)
    assert id_jp_1 != id_jp_2
    assert pattern.match(id_long)
    assert len(id_long) <= 64


def test_build_batch_dict_from_dir_empty_raises(tmp_path: Path) -> None:
    with pytest.raises(JobValidationError):
        dir_batch.build_batch_dict_from_dir(tmp_path)


def test_build_batch_dict_and_generate_only_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    img_dir = tmp_path / "images"
    img_dir.mkdir()
    (img_dir / "sample_01.png").write_bytes(b"png1")
    (img_dir / "日本語 画像.jpeg").write_bytes(b"jpg2")
    out_batch = tmp_path / "out" / "auto.json"

    exit_code = dir_batch.main(
        [
            "--input-dir",
            str(img_dir),
            "--output-batch",
            str(out_batch),
            "--batch-id",
            "test_auto_i2v",
            "--generate-only",
        ]
    )
    assert exit_code == 0
    stdout_data = json.loads(capsys.readouterr().out)
    assert stdout_data["batch_id"] == "test_auto_i2v"
    assert stdout_data["job_count"] == 2
    assert out_batch.is_file()

    saved = json.loads(out_batch.read_text(encoding="utf-8"))
    assert saved["model_name"] == "minimax_h3"
    assert len(saved["jobs"]) == 2
    assert saved["jobs"][0]["duration_sec"] == 10
    assert saved["jobs"][0]["input_assets"]["first_frame"]["source"] == "local"
    assert saved["jobs"][0]["prompt"] == dir_batch.DEFAULT_I2V_HIP_SWAY_PROMPT


def test_main_invokes_pipeline_with_vm_profiles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    img_dir = tmp_path / "images"
    img_dir.mkdir()
    (img_dir / "clip.png").write_bytes(b"png")
    out_batch = tmp_path / "auto.json"
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("custom prompt text", encoding="utf-8")

    captured: dict[str, Any] = {}

    def fake_pipeline(request: Any) -> BatchSummaryDto:
        captured["request"] = request
        return BatchSummaryDto(
            execution_id="exec-1",
            batch_id="auto_batch_run",
            final_status="completed",
            succeeded_count=1,
            failed_count=0,
            skipped_count=0,
            cu_consumed=0.0,
            vm_stopped_verified=True,
            error_code=None,
        )

    monkeypatch.setattr(dir_batch, "run_batch_pipeline", fake_pipeline)
    exit_code = dir_batch.main(
        [
            "--input-dir",
            str(img_dir),
            "--output-batch",
            str(out_batch),
            "--batch-id",
            "auto_batch_run",
            "--prompt-file",
            str(prompt_file),
            "--vm-profiles",
            "A100,G4",
            "--dry-run",
        ]
    )
    assert exit_code == 0
    assert captured["request"].batch_spec_path == out_batch.resolve()
    assert captured["request"].dry_run is True
    assert captured["request"].vm_profiles == (("A100", False), ("G4", False))
    saved = json.loads(out_batch.read_text(encoding="utf-8"))
    assert saved["jobs"][0]["prompt"] == "custom prompt text"
    summary = json.loads(capsys.readouterr().out)
    assert summary["final_status"] == "completed"


def test_main_requires_input_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CCR_INPUT_DIR", raising=False)
    assert dir_batch.main([]) == 1


def test_nested_loop_prompts_dir_and_repeats(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    img_dir = tmp_path / "images"
    img_dir.mkdir()
    (img_dir / "a.png").write_bytes(b"img1")
    (img_dir / "b.png").write_bytes(b"img2")

    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "p1.txt").write_text("prompt one", encoding="utf-8")
    (prompts_dir / "p2.txt").write_text("prompt two", encoding="utf-8")
    (prompts_dir / "empty.txt").write_text("   ", encoding="utf-8")

    out_batch = tmp_path / "nested.json"
    exit_code = dir_batch.main(
        [
            "--input-dir",
            str(img_dir),
            "--prompts-dir",
            str(prompts_dir),
            "--repeats",
            "2",
            "--loop-order",
            "prompt-first",
            "--output-batch",
            str(out_batch),
            "--batch-id",
            "nested_loop_test",
            "--generate-only",
        ]
    )
    assert exit_code == 0
    stdout_data = json.loads(capsys.readouterr().out)
    assert stdout_data["job_count"] == 8  # 2 images x 2 prompts x 2 repeats

    saved = json.loads(out_batch.read_text(encoding="utf-8"))
    job_ids = [j["job_id"] for j in saved["jobs"]]
    assert len(set(job_ids)) == 8
    # prompt-first order: first 4 jobs use prompt one (a x2, b x2), next 4 use prompt two
    assert [j["prompt"] for j in saved["jobs"][:4]] == ["prompt one"] * 4
    assert [j["prompt"] for j in saved["jobs"][4:]] == ["prompt two"] * 4
    assert saved["jobs"][0]["input_assets"]["first_frame"]["path"].endswith("a.png")
    assert saved["jobs"][2]["input_assets"]["first_frame"]["path"].endswith("b.png")


def test_build_batch_dict_rejects_invalid_repeats_and_conflicting_prompt_flags(tmp_path: Path) -> None:
    img_dir = tmp_path / "images"
    img_dir.mkdir()
    (img_dir / "a.png").write_bytes(b"img")
    with pytest.raises(JobValidationError):
        dir_batch.build_batch_dict_from_dir(img_dir, repeats=0)
    assert dir_batch.main(["--input-dir", str(img_dir), "--prompt", "x", "--prompts-dir", str(tmp_path)]) == 1


def test_expand_prompt_slots_modes_and_nested() -> None:
    import random

    template = "A {calm|bright} shot with {static camera|{slow dolly in|gentle pan}} and {literal_brace}."

    # none leaves text untouched
    assert dir_batch.expand_prompt_slots(template, mode="none") == [template]

    # random selects reproducibly with seed while keeping non-pipe braces intact
    picked_1 = dir_batch.expand_prompt_slots(template, mode="random", rng=random.Random(42))
    picked_2 = dir_batch.expand_prompt_slots(template, mode="random", rng=random.Random(42))
    assert picked_1 == picked_2
    assert len(picked_1) == 1
    assert "{literal_brace}" in picked_1[0]
    assert "|" not in picked_1[0]

    # cartesian expands all nested combinations (2 x 3 = 6)
    variants = dir_batch.expand_prompt_slots(template, mode="cartesian")
    assert len(variants) == 6
    assert len(set(variants)) == 6
    assert all("{literal_brace}" in v and "|" not in v for v in variants)

    # overflow guard
    with pytest.raises(JobValidationError, match="上限"):
        dir_batch.expand_prompt_slots("{a|b} {c|d} {e|f}", mode="cartesian", max_variants=4)


def test_cli_cartesian_and_random_slot_expansion(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    img_dir = tmp_path / "images"
    img_dir.mkdir()
    (img_dir / "a.png").write_bytes(b"img")
    prompt_file = tmp_path / "tpl.txt"
    prompt_file.write_text("Camera: {static|slow push-in}. Mood: {calm|playful}.", encoding="utf-8")
    out_batch = tmp_path / "expanded.json"

    # cartesian: 1 image x (2 x 2 = 4 variants) = 4 jobs
    assert (
        dir_batch.main(
            [
                "--input-dir",
                str(img_dir),
                "--prompt-file",
                str(prompt_file),
                "--expand-mode",
                "cartesian",
                "--output-batch",
                str(out_batch),
                "--batch-id",
                "slot_cartesian",
                "--generate-only",
            ]
        )
        == 0
    )
    info = json.loads(capsys.readouterr().out)
    assert info["job_count"] == 4
    saved = json.loads(out_batch.read_text(encoding="utf-8"))
    prompts = [j["prompt"] for j in saved["jobs"]]
    assert len(set(prompts)) == 4
    assert len({j["job_id"] for j in saved["jobs"]}) == 4

    # random with repeats=3 and fixed seed
    assert (
        dir_batch.main(
            [
                "--input-dir",
                str(img_dir),
                "--prompt-file",
                str(prompt_file),
                "--expand-mode",
                "random",
                "--expand-seed",
                "7",
                "--repeats",
                "3",
                "--output-batch",
                str(out_batch),
                "--batch-id",
                "slot_random",
                "--generate-only",
            ]
        )
        == 0
    )
    _ = capsys.readouterr()
    saved_rnd = json.loads(out_batch.read_text(encoding="utf-8"))
    assert len(saved_rnd["jobs"]) == 3
    assert all("|" not in j["prompt"] for j in saved_rnd["jobs"])
