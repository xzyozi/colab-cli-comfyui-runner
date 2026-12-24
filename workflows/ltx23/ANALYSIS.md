# LTX-2.3 (GGUF Q6 + 2段階 Spatial Upscale ×2) ワークフロー解析

元データは ComfyUI UI 形式（`version: 0.4`, `frontendVersion: 1.45.20`）の I2V（音声同時生成）グラフです。
保存ファイル [video_ltx23_i2v_upscale.json](./video_ltx23_i2v_upscale.json) では以下をサニタイズしています。

- Node `121`（Positive Prompt）の本文をプレースホルダー `"[REPLACE_WITH_POSITIVE_PROMPT]"` へ置換
- 実行に無関係な古い LTX-1 AV 残骸（`extra.prompt`）を除去

---

## 1. 全体パイプライン構成

```text
LoadImage (149) -> ResizeImagesByLongerEdge (151: 2560) -> LTXVPreprocess (152)
EmptyImage (111: 1440x1920) -> ImageScaleBy (104: 0.5 -> 720x960) -> GetImageSize (105)
                                                                      -> EmptyLTXVLatentVideo (108)
LTXVImgToVideoInplace (153, strength=0.8) + LTXVEmptyLatentAudio (171) -> LTXVConcatAVLatent (109)
-> Stage 1: SamplerCustomAdvanced (172: euler, cfg=1, ManualSigmas 8step)
-> LTXVSeparateAVLatent (116)
   - video -> LTXVLatentUpsampler (118: x2 -> 1440x1920) -> LTXVImgToVideoInplace (154, strength=0.8)
   - audio -> そのまま保持
-> LTXVConcatAVLatent (117)
-> Stage 2: SamplerCustomAdvanced (119: euler, cfg=1, ManualSigmas 4step)
-> LTXVSeparateAVLatent (124)
   - video -> VAEDecodeTiled (126: tile 512 / overlap 64 / temporal 2048 / overlap 8)
   - audio -> LTXVAudioVAEDecode (127)
-> CreateVideo (122: 30fps) -> SaveVideo (75: video/LTX-2.mp4)
```

---

## 2. 必須モデル資産一覧（実ノード参照）

| 種別 | 配置先 | 指定ファイル名 |
| :--- | :--- | :--- |
| Diffusion | `diffusion_models/` | `DasiwaLTX23_dragonleapV4_Q6.gguf` |
| Distilled LoRA | `loras/` | `ltx-2.3-22b-distilled-1.1_lora-dynamic_fro09_avg_rank_111_bf16.safetensors` (`0.4`) |
| Optional LoRA | `loras/` | `ltx-2.3-22b-distilled-lora-dynamic_fro09_avg_rank_105_bf16.safetensors` (`0.5`, バイパス) |
| Text Encoder | `text_encoders/` | `gemma-3-12b-it-heretic-v2_int8.safetensors` |
| CLIP Connector | `text_encoders/` | `ltx-2.3_text_projection_bf16.safetensors` (`DualCLIPLoader`, `ltxv`) |
| Video VAE | `vae/` | `LTX23_video_vae_bf16.safetensors` (`VAELoaderKJ`, `bf16`) |
| Audio VAE | `vae/` | `LTX23_audio_vae_bf16.safetensors` (`VAELoaderKJ`, `bf16`) |
| Upscaler | `latent_upscale_models/` | `ltx-2.3-spatial-upscaler-x2-1.1.safetensors` |

---

## 3. 必須カスタムノード（`nodes.txt`）

- `ComfyUI-GGUF`（Node `187`: `UnetLoaderGGUF`）
- `ComfyUI-KJNodes`（Nodes `174`, `175`: `VAELoaderKJ`）
- その他のノードはすべて `comfy-core` 標準ノード

---

## 4. 主要パラメータと `ccr` マッピング候補

| 役割 | ノード ID | 型 / ウィジェット | 現在値 |
| :--- | :--- | :--- | :--- |
| Positive Prompt | `121` | `CLIPTextEncode` | サニタイズ済み |
| Negative Prompt | `110` | `CLIPTextEncode` | 品質・透かし抑止 |
| Input Image | `149` | `LoadImage` | `06766.png` |
| Stage 1 Seed | `115` | `RandomNoise` | `randomize` |
| Stage 2 Seed | `114` | `RandomNoise` | `randomize` |
| Frame Count | `112` | `PrimitiveInt` | `211`（約 `7.03` 秒） |
| Frame Rate | `130` / `129` | `INT` / `FLOAT` | `30` fps |
| Base Canvas | `111` | `EmptyImage` | `1440x1920`（`3:4`） |
| Output Prefix | `75` | `SaveVideo` | `video/LTX-2` |

---

## 5. 注意点・検知した不整合

1. **メモ欄（Node `190`）と実ロードノードのファイル名が 3 箇所不一致**
   - Diffusion: `DasiwaLTX23_dragonleapV4_Q6.gguf`（メモ: `ltx-2.3-22b-dev_Q4_K_M.gguf`）
   - Text Encoder: `gemma-3-12b-it-heretic-v2_int8.safetensors`（メモ: `gemma_3_12B_it_fp4_mixed.safetensors`）
   - Upscaler: `ltx-2.3-spatial-upscaler-x2-1.1.safetensors`（メモ: `1.0`）
2. **入力画像と出力比率の独立**: Node `111` が `1440x1920`（`3:4`）固定のため、別比率の画像を入れると歪む可能性があります。
3. **VRAM・処理負荷が高い**: 211 frames × `1440x1920`（最終）＋ `Q6 GGUF` ＋ `Gemma-3 12B INT8` のため、`L4`（24GB）では OOM や長時間化リスクが高く **`A100` 以上推奨**。
4. **`setup.sh` に `latent_upscale_models` のシンボリックリンクが未対応**: 現行 [setup.sh](../../scripts/setup.sh) は `diffusion_models / text_encoders / vae / loras / embeddings` の 5 種のみリンクしているため、`ccr` 統合時は追加が必要。
5. **`SaveVideo` の API 出力形式と `ccr` 対応**: 現状は UI 形式のため、ComfyUI で API 形式 JSON へ書き出し、`model_manifest.json`（`node_mappings`）を作成する手順が必要。
6. **フレームレート既定表示**: Node `130` / `129` が `30` でリンク接続されるため実行時は `30fps` ですが、接続先ウィジェットの表示値は `25` のままです。
7. **`extra.prompt` の残骸**: 元ファイルには古い LTX-1 AV ワークフローの API 辞書が残っていました（サニタイズ版では除去済み）。
