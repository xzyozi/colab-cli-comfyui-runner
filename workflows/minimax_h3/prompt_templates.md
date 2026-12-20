# MiniMax H3 Ref2VA プロンプトテンプレート（基本 10 秒）

`workflows/minimax_h3_ref2va_char/`（および `minimax_h3` Ref2VA バリアント）向けの再利用可能な 10 秒動画プロンプトテンプレートです。
`model_manifest.json` および `batches/*.json` の既定 `duration_sec` は `10` 秒に設定されています。

---

## 1. input 画像レイアウトと `<Picture 1〜4>` の対応表

`workflow_api.json` の Node `167`（`Power Puter (rgthree)`）が自動切り抜きを行うサイズは以下の 3 種類です。
**プロンプトの `<Picture 1〜4>` 記述を、使用する input 画像の配置と必ず一致させてください。**

| サイズ | モード | `<Picture 1>` | `<Picture 2>` | `<Picture 3>` | `<Picture 4>` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `1344x832` | Mode 4 | 右列・正面顔アップ | 左1列・正面全身 | 左2列・側面全身 | 左3列・背面全身 |
| `1408x896` | Mode 0 | 正面顔 | 斜め45°顔 | 横顔 | 側面全身 |
| `1024x1024` | Mode 1 | 左上（顔1） | 右上（顔2） | 左下（顔3） | 右下（顔4） |

- 上記以外の解像度を入力すると、未切り抜きの画像全体が 4 枠すべてに渡ります。
- `Node 115`（`ResolutionSelector`）は現在 `16:9 (Widescreen)` 固定です。縦型 `9:16` にする場合はワークフロー側を変更してください。

---

## 2. 10 秒構成ベーステンプレート（差し替え式）

10 秒間を **0-3s（導入）→ 3-7s（メイン動作）→ 7-10s（締め・余韻）** に分けると動きが破綻しにくくなります。
`[...]` の部分を差し替えて `batches/*.json` の `prompt` へ貼り付けてください。

### 2-A. Mode 4（`1344x832`: 正面顔アップ＋全身3方向）用

```text
subject_definitions:
<Subject 1> is the woman shown across <Picture 1> (front face close-up), <Picture 2> (front full body), <Picture 3> (side full body), and <Picture 4> (back full body). She wears [OUTFIT_DESCRIPTION] consistently throughout the video (use the outfit from [OUTFIT_SOURCE_PICTURE] and ignore conflicting clothing or background details in other reference panels).

summary:
A 10-second [SHOT_SIZE] photorealistic live-action video of <Subject 1> in [LOCATION]. Over the full duration, she smoothly transitions from [ACTION_0_3S], to [ACTION_3_7S], and finishes with [ACTION_7_10S], preserving her facial identity, hairstyle, outfit, and body silhouette.

retention_analysis:
<Subject 1>: preserved - identical facial features, hairstyle, bangs, skin tone, outfit, and body proportions from <Picture 1>, <Picture 2>, <Picture 3>, and <Picture 4>.
background: [BACKGROUND_RULE] (clean, consistent [LOCATION]; do not copy studio gray walls or divider lines from the reference sheet).

detailed_description:
Cinematic photorealistic live-action footage captured in [LIGHTING]. [CAMERA_WORK].
- 0-3s: [ACTION_0_3S] with [EXPRESSION_START].
- 3-7s: [ACTION_3_7S] with natural weight shift, fluid hair motion, subtle fabric folds, and blinking.
- 7-10s: [ACTION_7_10S], settling naturally with [EXPRESSION_END] and steady breathing.
Audio: [AUDIO_DESCRIPTION].
```

### 2-B. Mode 0（`1408x896`: 顔3角度＋側面全身）用

`<Picture 1〜4>` の定義行だけ以下へ置き換えて使用します。

```text
subject_definitions:
<Subject 1> is the woman shown across <Picture 1> (front face), <Picture 2> (three-quarter face), and <Picture 3> (side profile), with the exact body proportions, outfit, and silhouette of <Picture 4>. She wears [OUTFIT_DESCRIPTION] consistently throughout the video.
```

---

## 3. プレースホルダー記入例

| プレースホルダー | 記入例 |
| :--- | :--- |
| `[SHOT_SIZE]` | `medium full shot` / `full body shot` / `medium shot` |
| `[LOCATION]` | `a warm sunlit living room` / `a clean minimalist studio` / `a quiet city street at golden hour` |
| `[LIGHTING]` | `soft warm natural daylight from the side` / `even cinematic studio lighting` |
| `[OUTFIT_SOURCE_PICTURE]` | `<Picture 2>`（全身枠を優先する場合） / `<Picture 1>`（アップ枠を優先する場合） |
| `[BACKGROUND_RULE]` | `replaced`（別背景へ差し替え） / `consistent`（スタジオ統一） |
| `[CAMERA_WORK]` | `Static tripod camera with very subtle natural breathing drift` / `Slow smooth push-in toward upper body` |
| `[AUDIO_DESCRIPTION]` | `strictly no background music, only subtle room ambience, soft fabric rustling, and gentle natural breathing` |

※ 否定語（`no text`, `no blur` 等）を増やしすぎず、維持したい内容と背景を肯定形で書くと安定します。BGM 抑止のみ `strictly no background music` を残しています。

---

## 4. すぐ使える 10 秒プリセット例（Mode 4 用）

### プリセット A：スタジオ・ターン＆ポーズ（プロフィール確認向け）

```text
subject_definitions:
<Subject 1> is the woman shown across <Picture 1> (front face close-up), <Picture 2> (front full body), <Picture 3> (side full body), and <Picture 4> (back full body). Keep the outfit shown in <Picture 2>, <Picture 3>, and <Picture 4> consistent throughout the video, and ignore any background props from the reference panels.

summary:
A 10-second full body photorealistic live-action video of <Subject 1> in a softly lit modern indoor studio. She faces forward, turns smoothly to show her side profile, looks back gently over her shoulder, and returns to a calm front-facing pose while keeping her face, hairstyle, outfit, and body proportions consistent.

retention_analysis:
<Subject 1>: preserved - identical facial identity, hairstyle, outfit, and body silhouette across <Picture 1>, <Picture 2>, <Picture 3>, and <Picture 4>.
background: replaced - seamless bright neutral indoor studio with soft floor shadow, free of panel borders or divider lines.

detailed_description:
Cinematic photorealistic live-action video with even soft key light and subtle rim lighting. Static tripod camera at chest height capturing the full silhouette cleanly.
- 0-3s: <Subject 1> stands facing the camera in a relaxed natural posture, blinking softly with a calm neutral expression and slight breathing motion.
- 3-7s: She smoothly pivots 90 degrees to her side profile, pauses briefly showing her posture and hair silhouette, then glances lightly over her shoulder toward the camera.
- 7-10s: She turns smoothly back toward the front, shifts her weight gently onto one leg, and offers a subtle confident smile as her hair settles naturally.
Audio: strictly no background music, only quiet studio room ambience, faint barefoot shift, soft fabric rustling, and gentle natural breathing.
```

### プリセット B：室内ライフスタイル（自然な佇まい・会話導入向け）

```text
subject_definitions:
<Subject 1> is the woman shown across <Picture 1> (front face close-up), <Picture 2> (front full body), <Picture 3> (side full body), and <Picture 4> (back full body). Keep the exact outfit shown in <Picture 2> consistent in every frame.

summary:
A 10-second medium full shot photorealistic live-action video of <Subject 1> standing by a sunlit window inside a cozy minimalist room. She gazes slightly outside, brushes her hair gently, turns toward the camera, and smiles warmly.

retention_analysis:
<Subject 1>: preserved - identical facial features, hair length, color, outfit, and proportions from <Picture 1>, <Picture 2>, <Picture 3>, and <Picture 4>.
background: replaced - cozy modern room with sheer white curtains, warm wooden floor, and soft daylight.

detailed_description:
Photorealistic cinematic live-action footage in soft afternoon window light. Smooth slow push-in camera from medium full shot to medium shot.
- 0-3s: <Subject 1> stands near the window looking softly toward the daylight, breathing naturally as the curtain drifts faintly.
- 3-7s: She lifts one hand slowly to tuck a strand of hair behind her ear while turning her shoulders and head toward the camera lens.
- 7-10s: Holding natural eye contact, her expression relaxes into a gentle warm smile, ending calmly with natural blinking and soft hair motion.
Audio: strictly no background music, only soft indoor room tone, faint curtain breeze, subtle clothing rustling, and gentle breathing.
```

### プリセット C：屋外シネマティック（歩行・振り返り向け）

```text
subject_definitions:
<Subject 1> is the woman shown across <Picture 1> (front face close-up), <Picture 2> (front full body), <Picture 3> (side full body), and <Picture 4> (back full body). Maintain the exact outfit from <Picture 2> and <Picture 3> throughout the clip.

summary:
A 10-second medium full shot photorealistic live-action video of <Subject 1> walking calmly along a sunlit tree-lined promenade, pausing mid-step to turn toward the camera as a light breeze moves her hair.

retention_analysis:
<Subject 1>: preserved - identical facial identity, hairstyle, outfit, and silhouette from <Picture 1>, <Picture 2>, <Picture 3>, and <Picture 4>.
background: replaced - clean sunlit outdoor walkway with soft bokeh trees and warm late-afternoon sky.

detailed_description:
Photorealistic cinematic live-action video in warm golden-hour sunlight with natural lens depth of field. Smooth tracking camera gently follows <Subject 1> before settling steady.
- 0-3s: <Subject 1> walks forward at a relaxed natural pace, her arms swinging lightly and hair swaying softly in the breeze.
- 3-7s: She slows to a natural stop, turning slightly into a three-quarter angle as sunlight catches her hair and shoulders.
- 7-10s: Looking toward the camera with a serene soft smile, she blinks naturally while a gentle breeze lifts loose strands of hair.
Audio: strictly no background music, only soft outdoor footsteps, light breeze rustling leaves, subtle fabric movement, and gentle breathing.
```

---

## 5. input 画像調整時のチェックリスト

- [ ] 画像解像度が `1344x832`（Mode 4）/ `1408x896`（Mode 0）/ `1024x1024`（Mode 1）のいずれかに揃っている
- [ ] アップ枠（`<Picture 1>`）と全身枠（`<Picture 2〜4>`）で衣装・髪型・背景の矛盾が最小化されている（やむを得ない場合は `subject_definitions` に優先枠を明記する）
- [ ] 分割境界線や不要な小物・別背景が人物に重なっていない
- [ ] `L4`（24GB VRAM）実行時の所要時間注意: 5 秒動画の実測が約 758 秒（`0.56 CU`）のため、10 秒動画では `L4` で `default_job_timeout_sec=1800` 秒付近・超過する可能性があります。10 秒本番は **`A100` / `G4` 優先** を推奨します。
