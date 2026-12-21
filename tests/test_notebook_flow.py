"""`notebooks/minimax_h3_verify.ipynb` のフローを模した自動検証テスト。

Colab / Google Drive / ネットワーク / subprocess をモックし、ノートブックの
コードセル（資産チェック・環境構築とワークフロー注入・出力履歴保存）を
そのまま exec して結果を検証する。GPU 確認セルと ComfyUI 起動セルは対象外。

- 実行: `uv run pytest tests/test_notebook_flow.py`
- ノートブックと workflows/ batches/ は作業ツリーのものを使う（git ref 非依存）。
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import types
from typing import Any
import urllib.request

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
NOTEBOOK_PATH = REPO_ROOT / "notebooks" / "minimax_h3_verify.ipynb"
WORKFLOW_REF2VA = "video_minimax_h3_ref2va_charprofile.json"
WORKFLOW_I2V = "video_minimax_h3_i2v.json"

COMMON_ASSETS = [
    "models/text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
    "models/vae/minimax_h3_video_vae_int8_convrot.safetensors",
    "models/vae/minimax_h3_audio_vae_fp32.safetensors",
]
REF2VA_ASSETS = COMMON_ASSETS + [
    "models/diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors",
    "models/loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors",
]
I2V_ASSETS = COMMON_ASSETS + [
    "models/diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors",
    "models/loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
]

pytestmark = pytest.mark.skipif(not NOTEBOOK_PATH.is_file(), reason="notebook not found")


def _load_code_cells() -> list[str]:
    nb = json.loads(NOTEBOOK_PATH.read_text(encoding="utf-8"))
    return ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]


def _find_cell(marker: str) -> str:
    hits = [src for src in _load_code_cells() if marker in src]
    assert len(hits) == 1, f"marker {marker!r} matched {len(hits)} cells"
    return hits[0]


class FakeResp:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> FakeResp:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class ColabSandbox:
    """`/content` を tmp_path に差し替えた疑似 Colab 環境。"""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.mp = monkeypatch
        self.content = root / "content"
        self.drive_base = self.content / "drive" / "MyDrive" / "ComfyUI"
        self.comfy = self.content / "ComfyUI"
        self.secret: str | None = None
        self.url_blocker: Callable[[str], bool] = lambda url: False
        self.history: dict[str, Any] | None = None
        self.run_calls: list[list[str]] = []
        self.fetched_urls: list[str] = []
        self.drive_base.mkdir(parents=True)

    # --- 入力の用意 ---
    def put_models(self, rels: list[str]) -> None:
        for rel in rels:
            path = self.drive_base / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"0")

    def put_input(self, rel: str) -> None:
        path = self.drive_base / "input" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x89PNG")

    # --- モック ---
    def _urlopen(self, url: Any, timeout: float | None = None) -> FakeResp:
        url_s = str(url)
        self.fetched_urls.append(url_s)
        if "127.0.0.1" in url_s:
            if self.history is None:
                raise OSError("ComfyUI not running")
            return FakeResp(json.dumps(self.history).encode("utf-8"))
        m = re.search(r"/((?:workflows|batches)/.+)$", url_s)
        if self.url_blocker(url_s) or not m or not (REPO_ROOT / m.group(1)).is_file():
            raise OSError(f"HTTP Error 404: {url_s}")
        return FakeResp((REPO_ROOT / m.group(1)).read_bytes())

    def _run(self, cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.run_calls.append([str(c) for c in cmd])
        if cmd[0] == "curl":
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"x")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    @staticmethod
    def _symlink(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        shutil.copytree(src, dst)  # Windows で権限不要にするためコピーで代替

    def run_cell(self, marker: str, overrides: dict[str, str] | None = None) -> str:
        src = _find_cell(marker).replace("/content", self.content.as_posix())
        src = src.replace("/tmp/comfyui.log", (self.root / "comfyui.log").as_posix())
        for key, value in (overrides or {}).items():
            src, n = re.subn(rf"^{key} = .*$", f"{key} = {value}", src, count=1, flags=re.M)
            assert n == 1, f"override target not found: {key}"

        secret = self.secret

        def _get(name: str) -> str:
            if secret is None:
                raise KeyError(name)
            return secret

        colab = types.ModuleType("google.colab")
        setattr(colab, "drive", types.SimpleNamespace(mount=lambda p: None, flush_and_unmount=lambda: None))
        setattr(colab, "userdata", types.SimpleNamespace(get=_get))
        google = types.ModuleType("google")
        setattr(google, "colab", colab)

        self.mp.setitem(sys.modules, "google", google)
        self.mp.setitem(sys.modules, "google.colab", colab)
        self.mp.setattr(subprocess, "run", self._run)
        self.mp.setattr(os, "symlink", self._symlink)
        self.mp.setattr(urllib.request, "urlopen", self._urlopen)
        self.mp.setattr(shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            exec(compile(src, "notebook_cell", "exec"), {"__name__": "__main__"})
        return buf.getvalue()

    def run_assets_cell(self, overrides: dict[str, str] | None = None) -> str:
        return self.run_cell("REQUIRED_ASSETS = COMMON_ASSETS", overrides)

    def run_setup_cell(self, overrides: dict[str, str] | None = None) -> str:
        return self.run_cell("def inject_ref2va_inputs", overrides)

    def run_output_cell(self) -> str:
        return self.run_cell("export_prompt_sidecars")

    def injected_workflow(self, filename: str) -> dict[str, Any]:
        path = self.comfy / "user" / "default" / "workflows" / filename
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return data


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ColabSandbox]:
    monkeypatch.setenv("CCR_WORKFLOW_MODE", "ref2va_charprofile")
    yield ColabSandbox(tmp_path, monkeypatch)


def node(wf: dict[str, Any], node_id: int) -> dict[str, Any]:
    found: dict[str, Any] = next(n for n in wf["nodes"] if n["id"] == node_id)
    return found


# ---------------------------------------------------------------------------
# セル: モデル資産チェック
# ---------------------------------------------------------------------------
def test_assets_cell_ok_when_all_present(sandbox: ColabSandbox) -> None:
    sandbox.put_models(REF2VA_ASSETS)
    out = sandbox.run_assets_cell()
    assert "全必須モデル 5 ファイルの確認が完了" in out
    assert "mode=ref2va_charprofile" in out


def test_assets_cell_reports_missing_lora(sandbox: ColabSandbox) -> None:
    sandbox.put_models(REF2VA_ASSETS[:-1])
    with pytest.raises(FileNotFoundError) as exc:
        sandbox.run_assets_cell()
    assert "ref2v_turbo_4step" in str(exc.value)
    assert "--with-ref2va" in str(exc.value)


def test_assets_cell_i2v_mode(sandbox: ColabSandbox) -> None:
    sandbox.put_models(I2V_ASSETS)
    out = sandbox.run_assets_cell({"WORKFLOW_MODE": '"i2v"'})
    assert "mode=i2v" in out


# ---------------------------------------------------------------------------
# セル: 環境構築・ワークフロー注入 (ref2va)
# ---------------------------------------------------------------------------
def test_setup_ref2va_autodetects_all_images(sandbox: ColabSandbox) -> None:
    for name in ("CharProfile_00010_.png", "SXY-0006_costume.webp", "bg_45.png"):
        sandbox.put_input(name)
    out = sandbox.run_setup_cell()
    wf = sandbox.injected_workflow(WORKFLOW_REF2VA)

    assert node(wf, 164)["widgets_values"][0] == "drive_assets/CharProfile_00010_.png"
    assert node(wf, 172)["widgets_values"][0] == "drive_assets/SXY-0006_costume.webp"
    assert node(wf, 173)["widgets_values"][0] == "drive_assets/bg_45.png"
    assert node(wf, 172).get("mode") != 2
    assert node(wf, 173).get("mode") != 2

    default_prompt = (sandbox.drive_base / "prompts" / "ref2va_default.txt").read_text(encoding="utf-8").strip()
    assert node(wf, 138)["widgets_values"][0].strip() == default_prompt
    for rel in ("custom_nodes/ccr_autoload/js/autoload.js", "custom_nodes/ccr_autoload/__init__.py"):
        assert (sandbox.comfy / rel).is_file()
    assert "CIVITAI_TOKEN 未設定" in out
    assert not any(c[0] == "curl" for c in sandbox.run_calls)


def test_setup_ref2va_skips_missing_costume_and_background(sandbox: ColabSandbox) -> None:
    sandbox.put_input("CharProfile_00010_.png")
    out = sandbox.run_setup_cell()
    wf = sandbox.injected_workflow(WORKFLOW_REF2VA)

    inputs = {i["name"]: i for i in node(wf, 136)["inputs"]}
    assert inputs["ref_images.ref_image_4"]["link"] is None
    assert inputs["ref_images.ref_image_5"]["link"] is None
    assert node(wf, 172)["mode"] == 2
    assert node(wf, 173)["mode"] == 2
    link_ids = {link[0] for link in wf["links"]}
    dangling = [
        (n["id"], i["name"]) for n in wf["nodes"] for i in n.get("inputs", []) if i.get("link") not in (None, *link_ids)
    ]
    assert dangling == []
    assert out.count("[INFO]") == 2


def test_setup_ref2va_overrides(sandbox: ColabSandbox) -> None:
    sandbox.put_input("CharProfile_00010_.png")
    sandbox.run_setup_cell(
        {
            "PROMPT_OVERRIDE": '"TEST PROMPT 日本語"',
            "SEED_OVERRIDE": "12345",
            "DURATION_OVERRIDE": "7",
            "TURBO_4STEP_OVERRIDE": "False",
        }
    )
    wf = sandbox.injected_workflow(WORKFLOW_REF2VA)
    assert node(wf, 138)["widgets_values"] == ["TEST PROMPT 日本語"]
    assert node(wf, 136)["widgets_values"][0] == "TEST PROMPT 日本語"
    assert node(wf, 129)["widgets_values"][0] == 12345
    assert node(wf, 132)["widgets_values"] == [7.0]
    for node_id in (141, 142, 146):
        assert node(wf, node_id)["widgets_values"] == [False]


def test_setup_downloads_loras_with_colab_secret_without_leaking(sandbox: ColabSandbox) -> None:
    sandbox.secret = "dummy-token-value"
    sandbox.put_input("CharProfile_00010_.png")
    out = sandbox.run_setup_cell()
    curls = [c for c in sandbox.run_calls if c[0] == "curl"]
    assert len(curls) == 2
    assert "dummy-token-value" not in out


def test_setup_falls_back_to_second_raw_base(sandbox: ColabSandbox) -> None:
    """先頭の RAW_BASE（develop）が 404 でも、2番目（作業ブランチ）から取得できる。"""
    sandbox.url_blocker = lambda url: "/develop/" in url
    sandbox.put_input("CharProfile_00010_.png")
    out = sandbox.run_setup_cell()
    assert f"Downloaded {WORKFLOW_REF2VA} from:" in out
    assert "/feat/minimax-h3-ref2va-charprofile/" in out


def test_setup_prefers_drive_workflow_over_raw_base(sandbox: ColabSandbox) -> None:
    """Drive の workflows/ に定義があれば GitHub (develop 等) より優先して読み込み警告を出す。"""
    wf_src = (REPO_ROOT / "workflows" / "minimax_h3" / WORKFLOW_REF2VA).read_bytes()
    wf_dir = sandbox.drive_base / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / WORKFLOW_REF2VA).write_bytes(wf_src)
    (wf_dir / "model_manifest.json").write_text('{"schema_version":"1.0"}', encoding="utf-8")
    sandbox.put_input("CharProfile_00010_.png")
    out = sandbox.run_setup_cell()
    assert f"Loaded {WORKFLOW_REF2VA} from: drive:" in out
    assert "[WARN] Drive 側のワークフロー定義を優先使用しています" in out
    assert "[Workflow Config] model_manifest.json: drive:" in out
    assert (
        "[Workflow Config] workflow_api.json: "
        "https://raw.githubusercontent.com/xzyozi/colab-cli-comfyui-runner/develop/workflows/minimax_h3/workflow_api.json"
        in out
    )


def test_setup_broken_drive_workflow_falls_back_to_github(sandbox: ColabSandbox) -> None:
    """Drive のワークフロー JSON が破損していても警告を出して GitHub へフォールバックする。"""
    wf_dir = sandbox.drive_base / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / WORKFLOW_REF2VA).write_text('{"nodes": [', encoding="utf-8")
    sandbox.put_input("CharProfile_00010_.png")
    out = sandbox.run_setup_cell()
    assert "[WARN] Drive JSON が破損しているためスキップして GitHub へフォールバックします" in out
    assert f"Downloaded {WORKFLOW_REF2VA} from: https://" in out
    wf = sandbox.injected_workflow(WORKFLOW_REF2VA)
    assert node(wf, 164)["widgets_values"][0] == "drive_assets/CharProfile_00010_.png"


def test_setup_invalid_drive_nodes_and_input_json_fall_back(sandbox: ColabSandbox) -> None:
    """Drive の空 nodes.txt や破損した input JSON があっても警告を出して安全にフォールバックする。"""
    wf_dir = sandbox.drive_base / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "nodes.txt").write_text("# comment only\n\n", encoding="utf-8")
    sandbox.put_input("CharProfile_00010_.png")
    (sandbox.drive_base / "input" / "ref2va_input.json").write_text("{broken", encoding="utf-8")
    out = sandbox.run_setup_cell()
    assert "[WARN] Drive nodes.txt が空またはコメントのみのため" in out
    assert "Loaded nodes.txt from: https://" in out
    assert "[WARN] Drive 入力 JSON が破損しているためスキップします" in out


def test_setup_batches_json_prefers_drive_and_falls_back_when_broken(sandbox: ColabSandbox) -> None:
    """batches/ JSON も Drive を優先し、破損時は GitHub へフォールバックする。"""
    batch_dir = sandbox.drive_base / "batches"
    batch_dir.mkdir(parents=True, exist_ok=True)
    custom_batch = {"jobs": [{"prompt": "DRIVE BATCH PROMPT", "duration_sec": 6}]}
    (batch_dir / "minimax_h3_ref2va_charprofile_input.json").write_text(
        json.dumps(custom_batch),
        encoding="utf-8",
    )
    sandbox.put_input("CharProfile_00010_.png")
    out = sandbox.run_setup_cell()
    assert "[WARN] Drive 側のバッチ定義を優先使用しています" in out
    wf = sandbox.injected_workflow(WORKFLOW_REF2VA)
    assert node(wf, 138)["widgets_values"] == ["DRIVE BATCH PROMPT"]
    assert node(wf, 132)["widgets_values"] == [6.0]

    # 破損時はフォールバック
    (batch_dir / "minimax_h3_ref2va_charprofile_input.json").write_text("{invalid", encoding="utf-8")
    (sandbox.drive_base / "prompts" / "ref2va_default.txt").unlink()
    out2 = sandbox.run_setup_cell()
    assert "[WARN] Drive JSON が破損しているためスキップして GitHub へフォールバックします" in out2


# ---------------------------------------------------------------------------
# セル: 環境構築 (i2v 回帰)
# ---------------------------------------------------------------------------
def test_setup_i2v_injects_first_frame(sandbox: ColabSandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CCR_WORKFLOW_MODE", "i2v")
    sandbox.put_input("first_frame.png")
    sandbox.run_setup_cell()
    wf = sandbox.injected_workflow(WORKFLOW_I2V)
    assert node(wf, 182)["widgets_values"][0] == "drive_assets/first_frame.png"


# ---------------------------------------------------------------------------
# セル: 出力履歴 -> .prompt.txt
# ---------------------------------------------------------------------------
def test_output_cell_writes_prompt_sidecar(sandbox: ColabSandbox) -> None:
    out_dir = sandbox.drive_base / "output"
    out_dir.mkdir(parents=True)
    (out_dir / "vid_00001.mp4").write_bytes(b"0" * 1024)
    sandbox.history = {
        "pid-1": {
            "prompt": [
                0,
                "pid-1",
                {
                    "1": {"class_type": "PrimitiveStringMultiline", "inputs": {"value": "hello prompt"}},
                    "2": {"class_type": "KSampler", "inputs": {"seed": 42}},
                },
            ],
            "outputs": {"9": {"videos": [{"filename": "vid_00001.mp4", "subfolder": "", "type": "output"}]}},
        }
    }
    out = sandbox.run_output_cell()
    sidecar = (out_dir / "vid_00001.prompt.txt").read_text(encoding="utf-8")
    assert "hello prompt" in sidecar
    assert "# seed: 42" in sidecar
    assert "1 件の .prompt.txt" in out


# ---------------------------------------------------------------------------
# 静的チェック: 参照ファイル整合
# ---------------------------------------------------------------------------
def test_static_references_are_consistent() -> None:
    wf = json.loads((REPO_ROOT / "workflows" / "minimax_h3" / WORKFLOW_REF2VA).read_text(encoding="utf-8"))
    ids = {n["id"] for n in wf["nodes"]}
    required = {129, 132, 136, 138, 141, 142, 146, 164, 172, 173}
    assert required <= ids, f"missing nodes: {required - ids}"

    batch = json.loads((REPO_ROOT / "batches" / "minimax_h3_ref2va_charprofile_input.json").read_text(encoding="utf-8"))
    job = batch["jobs"][0] if isinstance(batch.get("jobs"), list) else batch
    assert isinstance(job.get("prompt"), str) and job["prompt"].strip()

    stage = (REPO_ROOT / "scripts" / "stage_minimax_h3.sh").read_text(encoding="utf-8")
    assert "minimax_h3_ref2va_pruned_int8_convrot" in stage
    assert "ref2v_turbo_4step" in stage

    setup_sh = (REPO_ROOT / "scripts" / "setup.sh").read_text(encoding="utf-8")
    assert "repo_url=\"${repo_url%$'\\r'}\"" in setup_sh


def test_setup_configures_autoload_api_export(sandbox: ColabSandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """ccr_autoload に API 形式自動保存エンドポイントとバリアント別ファイル名が書き込まれる。"""
    sandbox.put_input("CharProfile_00010_.png")
    sandbox.put_input("costume_01.webp")
    sandbox.put_input("bg_01.png")
    out_full = sandbox.run_setup_cell()
    assert "[API Export]" in out_full

    ext_dir = sandbox.comfy / "custom_nodes" / "ccr_autoload"
    init_src = (ext_dir / "__init__.py").read_text(encoding="utf-8")
    ast.parse(init_src)
    assert "/ccr/export_api" in init_src
    assert (sandbox.drive_base / "workflows" / "exported").as_posix() in init_src

    autoload_js = (ext_dir / "js" / "autoload.js").read_text(encoding="utf-8")
    assert "app.graphToPrompt()" in autoload_js
    assert "workflow_api_ref2va_full.json" in autoload_js

    # I2V モード時は workflow_api_i2v.json
    monkeypatch.setenv("CCR_WORKFLOW_MODE", "i2v")
    sandbox.put_input("first_frame.png")
    sandbox.run_setup_cell()
    autoload_i2v = (ext_dir / "js" / "autoload.js").read_text(encoding="utf-8")
    assert "workflow_api_i2v.json" in autoload_i2v


def test_minimax_h3_manifest_templates_validate_and_inject() -> None:
    """I2V / Ref2VA マニフェスト雛形が ModelManifest 検証と dry-run 用パラメータ注入を通過する。"""
    from colab_cli_comfyui_runner.models import BatchSpec, ModelManifest
    from colab_cli_comfyui_runner.workflow import inject_workflow_params, resolve_job_parameters

    i2v_raw = json.loads((REPO_ROOT / "workflows" / "minimax_h3" / "model_manifest.template.json").read_text("utf-8"))
    i2v_manifest = ModelManifest.from_dict(i2v_raw, expected_model_name="minimax_h3")
    i2v_batch_raw = json.loads((REPO_ROOT / "batches" / "minimax_h3_i2v_input.json").read_text("utf-8"))
    i2v_batch = BatchSpec.from_dict(i2v_batch_raw, duration_bounds=i2v_manifest.duration_bounds)
    i2v_api_stub = {
        target.node_id: {"class_type": "Stub", "inputs": {target.input_key: ""}}
        for target in i2v_manifest.node_mappings.values()
    }
    params = resolve_job_parameters(i2v_batch.jobs[0], i2v_manifest, seed_generator=lambda: 7)
    injected_i2v = inject_workflow_params(
        i2v_api_stub,
        i2v_manifest,
        i2v_batch.jobs[0],
        batch_id=i2v_batch.batch_id,
        resolved_params=params,
        uploaded_local_assets={},
    )
    assert injected_i2v["173"]["inputs"]["value"] == i2v_batch.jobs[0].prompt
    assert injected_i2v["182"]["inputs"]["image"] == "drive_assets/example.png"

    ref2va_raw = json.loads(
        (REPO_ROOT / "workflows" / "minimax_h3" / "ref2va_manifest.template.json").read_text("utf-8")
    )
    ref2va_manifest = ModelManifest.from_dict(ref2va_raw, expected_model_name="minimax_h3_ref2va_full")
    ref2va_batch_raw = json.loads(
        (REPO_ROOT / "batches" / "minimax_h3_ref2va_charprofile_input.json").read_text("utf-8")
    )
    ref2va_batch_raw["model_name"] = "minimax_h3_ref2va_full"
    ref2va_batch = BatchSpec.from_dict(ref2va_batch_raw, duration_bounds=ref2va_manifest.duration_bounds)
    ref2va_api_stub = {
        target.node_id: {"class_type": "Stub", "inputs": {target.input_key: ""}}
        for target in ref2va_manifest.node_mappings.values()
    }
    params2 = resolve_job_parameters(ref2va_batch.jobs[0], ref2va_manifest, seed_generator=lambda: 11)
    injected_ref2va = inject_workflow_params(
        ref2va_api_stub,
        ref2va_manifest,
        ref2va_batch.jobs[0],
        batch_id=ref2va_batch.batch_id,
        resolved_params=params2,
        uploaded_local_assets={},
    )
    assert injected_ref2va["164"]["inputs"]["image"] == "drive_assets/charprofile.png"
    assert injected_ref2va["172"]["inputs"]["image"] == "drive_assets/costume.png"
    assert injected_ref2va["173"]["inputs"]["image"] == "drive_assets/background.png"


def test_minimax_h3_ref2va_char_real_api_manifest_and_batch() -> None:
    """実機出力 workflow_api.json と model_manifest.json / batch JSON の整合と非破壊注入を検証する。"""
    from colab_cli_comfyui_runner.models import BatchSpec, ModelManifest
    from colab_cli_comfyui_runner.workflow import inject_workflow_params, resolve_job_parameters

    model_dir = REPO_ROOT / "workflows" / "minimax_h3_ref2va_char"
    manifest = ModelManifest.from_dict(
        json.loads((model_dir / "model_manifest.json").read_text("utf-8")),
        expected_model_name="minimax_h3_ref2va_char",
    )
    api_tpl = json.loads((model_dir / manifest.workflow_template_path).read_text("utf-8"))
    batch = BatchSpec.from_dict(
        json.loads((REPO_ROOT / "batches" / "minimax_h3_ref2va_char_input.json").read_text("utf-8")),
        duration_bounds=manifest.duration_bounds,
    )
    params = resolve_job_parameters(batch.jobs[0], manifest, seed_generator=lambda: 99)
    injected = inject_workflow_params(
        api_tpl,
        manifest,
        batch.jobs[0],
        batch_id=batch.batch_id,
        resolved_params=params,
        uploaded_local_assets={},
    )
    assert injected["138"]["inputs"]["value"] == batch.jobs[0].prompt
    assert injected["132"]["inputs"]["value"] == 10
    assert injected["129"]["inputs"]["noise_seed"] == 99
    assert injected["164"]["inputs"]["image"] == "drive_assets/charprofile.png"
    assert injected["174"]["inputs"]["filename_prefix"] == "minimax_h3_ref2va_char/h3_ref2va_char_001/ref2va_char_001"
    assert "172" not in injected
    assert "173" not in injected


def test_minimax_h3_i2v_real_api_manifest_and_batch() -> None:
    """I2V 実機出力 workflow_api.json と model_manifest.json / batch JSON の整合と非破壊注入を検証する。"""
    from colab_cli_comfyui_runner.models import BatchSpec, ModelManifest
    from colab_cli_comfyui_runner.workflow import inject_workflow_params, resolve_job_parameters

    model_dir = REPO_ROOT / "workflows" / "minimax_h3"
    manifest = ModelManifest.from_dict(
        json.loads((model_dir / "model_manifest.json").read_text("utf-8")),
        expected_model_name="minimax_h3",
    )
    api_tpl = json.loads((model_dir / manifest.workflow_template_path).read_text("utf-8"))
    batch = BatchSpec.from_dict(
        json.loads((REPO_ROOT / "batches" / "minimax_h3_i2v_input.json").read_text("utf-8")),
        duration_bounds=manifest.duration_bounds,
    )
    params = resolve_job_parameters(batch.jobs[0], manifest, seed_generator=lambda: 77)
    injected = inject_workflow_params(
        api_tpl,
        manifest,
        batch.jobs[0],
        batch_id=batch.batch_id,
        resolved_params=params,
        uploaded_local_assets={},
    )
    assert injected["173"]["inputs"]["value"] == batch.jobs[0].prompt
    assert injected["132"]["inputs"]["value"] == 10
    assert injected["154"]["inputs"]["noise_seed"] == 77
    assert injected["182"]["inputs"]["image"] == "drive_assets/example.png"
    assert injected["119"]["inputs"]["filename_prefix"] == "minimax_h3/h3_i2v_input_001/dance_001"
