# MiniMax H3 Workflows (`ccr` CLI / Colab ノートブック共通)

## 1. Colab からの API 形式自動エクスポート（Issue #8 Step 1）
`notebooks/minimax_h3_verify.ipynb`（`AUTO_EXPORT_API = True`）で ComfyUI Web UI を開くと、
`ccr_autoload` がグラフ読込後に `app.graphToPrompt()` を実行し、Google Drive 上の以下へ自動保存します：

- I2V: `MyDrive/ComfyUI/workflows/exported/workflow_api_i2v.json`
- Ref2VA（組み合わせ別）:
  - キャラ＋衣装＋背景: `workflow_api_ref2va_full.json`
  - キャラ＋衣装のみ: `workflow_api_ref2va_costume.json`
  - キャラ＋背景のみ: `workflow_api_ref2va_bg.json`
  - キャラのみ: `workflow_api_ref2va_char.json`

## 2. `ccr` CLI 用の配置手順（案 A: 組み合わせ別バリアント）
1. Drive `workflows/exported/` から取得した API 形式 JSON を `workflow_api.json` として配置する。
2. 対応するテンプレートを基に `model_manifest.json` を作成し、実際のノード ID（特に追加 LoRA を使う場合は Power Lora Loader Node `137` / `165` の `on`・ファイル名）を確認する。
   - **I2V**: `workflows/minimax_h3/` へ `workflow_api.json` と `model_manifest.json`（雛形: `model_manifest.template.json`）を配置
   - **Ref2VA**: `workflows/<variant_name>/`（例: `minimax_h3_ref2va_full`、`minimax_h3_ref2va_char` 等）へ `workflow_api.json`、`nodes.txt`、および不要な `costume_image` / `background_image` を除いた `model_manifest.json`（雛形: `ref2va_manifest.template.json`）を配置
3. `width` / `height` は `ResolutionSelector`（Node `115`）経由でリンク接続されているため、固定解像度（`9:16`）で運用する場合は `node_mappings` へ含めないこと。
4. 疎通検証（0 CU）:
   ```powershell
   uv run python scripts/run_batch.py --batch batches/minimax_h3_i2v_input.json --dry-run
   ```
