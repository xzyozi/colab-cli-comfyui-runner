# MiniMax H3 Ref2VA プロンプトフォーマット & テンプレート（公式 6 セクション準拠・10 秒）

公式 `MiniMax-AI/MiniMax-H3`（`skills/h3-prompt-writing/references/ref-en.txt`）および ComfyUI Wiki / 解説記事に基づき、`workflows/minimax_h3_ref2va_char/` 向けの **6 セクション構造化フォーマット** を整理したリファレンスです。

- 既定尺: `duration_sec: 10`（`model_manifest.json` / `batches/*.json`）
- 記述言語: 説明文は **英語** 固定（セリフ `<d>...</d>` 内・歌詞・画面内文字のみ元言語可）

---

## 1. 公式 6 セクション構造（順序固定）

Ref2VA では自由文の 1 段落にまとめず、**空行で区切った以下 6 セクションをこの順序** で記述します。

| 順 | セクション名 | 役割 | 必須ルール・目安 |
| :- | :--- | :--- | :--- |
| 1 | `subject_definitions:` | 参照素材の役割定義 | `<Subject N>`, `<Picture N>` を定義 |
| 2 | `summary:` | 動画全体の要約 | 1〜2 文で動作と参照関係を要約 |
| 3 | `retention_analysis:` | 保持・破棄・変更の指定 | 1 素材 1 行でマーカー付き記述 |
| 4 | `detailed_description:` | 映像・カメラ・セリフ | 時系列 `[Shot N]`、目安 350〜500 語 |
| 5 | `overall_soundscape:` | 環境音・効果音（非言語） | 1〜4 文。セリフ・BGM は重複させない |
| 6 | `non_diegetic_music:` | 劇伴 BGM（視聴者のみ） | 1〜3 文。不要時は `N/A` |

### 1.1 `retention_analysis:` の関係マーカー

| マーカー | 意味・使い分け |
| :--- | :--- |
| `fully_preserved` | 顔・髪型・衣装・比率等を完全維持（新しい動作が入っても維持ならこちら） |
| `partially_preserved` | 同一性は維持しつつ、一部の属性（髪・衣装・構図等）を変更・適応 |
| `reference` / `attribute_transfer` | 動き・声質・スタイル・特定属性のみ参照転送 |
| `replaced` | 参照シートの背景や境界線、既存被写体を別要素へ差し替え |

※ スタジオ白/灰背景やパネル区切り線が生成結果に混入しやすいため、`retention_analysis` で「破棄して新背景へ置換する」旨を明記するのがポイントです。

### 1.2 映像・カメラ・ショット遷移の書き方（`detailed_description:`）

- 冒頭 1〜2 文で画風（例: `Photorealistic cinematic live-action video...`）と光を定義。
- 1 ショットごとに **主要なカメラワークは 1 つ** に絞る（`static tripod camera`, `slow dolly in`, `tracking shot`, `pan right` 等）。
- カットを切り替える場合は正確なタイムスタンプを明記する:
  - 例: `At 00:05.000, the camera cuts to [Shot 2], a tight close-up of ...`
- 否定語（`no blur`, `no text` 等）の羅列は避け、維持・置換したい内容を肯定形で書く。

### 1.3 音声・セリフの分離ルール（最重要）

| 音の種類 | 書く場所 | 記述ルール |
| :--- | :--- | :--- |
| セリフ・歌声・劇中音 | `detailed_description:` | 引用符 `"` は使わず `<d>[Language] ...</d>` |
| 環境音・足音・衣擦れ・呼吸 | `overall_soundscape:` | 1〜4 文の連続段落（完全無音のみ `N/A`） |
| BGM・劇伴（非ダイジェティック） | `non_diegetic_music:` | 楽器・テンポ・強弱で記述（不要時は `N/A`） |

**セリフ記述例（話者 ID と声質は `<d>` の外に英語で記述）:**

```text
<Subject 1> looks toward the camera and speaks in a soft, calm voice (S1): <d>[Japanese] 今日はいい天気ですね。</d>
```

---

## 2. 本リポジトリの input 画像レイアウトと `<Picture 1〜4>` 対応表

`workflow_api.json` の Node `167`（`Power Puter (rgthree)`）が自動切り抜きを行うのは以下 3 サイズのみです。**`subject_definitions:` のタグ番号と必ず一致させてください。**

| サイズ | モード | `<Picture 1>` | `<Picture 2>` | `<Picture 3>` | `<Picture 4>` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `1344x832` | Mode 4 | 右列・正面顔アップ | 左1列・正面全身 | 左2列・側面全身 | 左3列・背面全身 |
| `1408x896` | Mode 0 | 正面顔 | 斜め45°顔 | 横顔 | 側面全身 |
| `1024x1024` | Mode 1 | 左上（顔1） | 右上（顔2） | 左下（顔3） | 右下（顔4） |

- 上記以外のサイズは未切り抜きの画像全体が 4 枠すべてへ渡ります。
- `Node 115`（`ResolutionSelector`）は現在 `16:9 (Widescreen)` 固定です。`9:16` を使う場合はワークフロー側を変更してください。

---

## 3. 空フォーマット（コピー用スケルトン・10 秒）

```text
subject_definitions:
<Subject 1> is the woman shown across <Picture 1> ([PIC1_ROLE]), <Picture 2> ([PIC2_ROLE]), <Picture 3> ([PIC3_ROLE]), and <Picture 4> ([PIC4_ROLE]). She wears [OUTFIT_DESCRIPTION] consistently throughout the video (use [OUTFIT_SOURCE_PICTURE] as the outfit reference).

summary:
A 10-second [SHOT_SIZE] photorealistic live-action video of <Subject 1> in [LOCATION]. She [ACTION_SUMMARY] while preserving her exact facial identity, hairstyle, outfit, and body proportions from the reference images.

retention_analysis:
<Subject 1> ([SHOT_LIST]): fully_preserved - identical facial features, hairstyle, bangs, skin tone, outfit from [OUTFIT_SOURCE_PICTURE], and body proportions across <Picture 1>, <Picture 2>, <Picture 3>, and <Picture 4>; new movements and expressions do not alter her core identity.
background: replaced - discard the reference studio background and any panel divider lines, replacing them cleanly with [LOCATION].

detailed_description:
Photorealistic cinematic live-action footage with [LIGHTING], captured on a natural 50mm lens with realistic skin texture and subtle depth of field.
[Shot 1] (00:00.000-00:05.000) [SHOT_SIZE]. [CAMERA_WORK_1]. [ACTION_0_5S_WITH_EXPRESSION]. [OPTIONAL_DIALOGUE_TAG]
At 00:05.000, the camera [TRANSITION_OR_CUTS_TO_SHOT_2] [CAMERA_WORK_2]. [ACTION_5_10S_WITH_EXPRESSION].

overall_soundscape:
[1-4 sentences: room tone, weather, footsteps, fabric rustling, gentle natural breathing. Do not repeat dialogue or BGM.]

non_diegetic_music:
[N/A OR 1-3 sentences specifying instrumentation, tempo, rhythm, and dynamics.]
```

---

## 4. すぐ使える 10 秒プリセット（Mode 4: `1344x832` 準拠）

### デフォルト（標準）：腰ふりダンス（1 ショット・BGM なし）

`batches/minimax_h3_ref2va_char_input.json` および `tmp_script/import_character_lab.py` の既定プロンプトです。

```text
subject_definitions:
<Subject 1> is the woman shown across <Picture 1> (front face close-up), <Picture 2> (front full body), <Picture 3> (side full body), and <Picture 4> (back full body). Her outfit follows <Picture 2>, <Picture 3>, and <Picture 4> consistently throughout the video.

summary:
A 10-second medium full shot photorealistic live-action video of <Subject 1> performing a smooth, rhythmic hip-sway dance in a softly lit modern indoor room while preserving her facial identity, hairstyle, outfit, and body proportions from the reference images.

retention_analysis:
<Subject 1> ([Shot 1]): fully_preserved - exact facial features, hairstyle, bangs, skin tone, outfit from <Picture 2>, <Picture 3>, and <Picture 4>, and body proportions remain consistent throughout the continuous dance motion.
background: replaced - warm, softly lit minimalist indoor studio room with a neutral backdrop and subtle floor shadow, discarding any reference sheet borders, divider lines, or conflicting panel backgrounds.

detailed_description:
Photorealistic cinematic live-action footage captured in soft warm indoor key lighting with gentle rim light tracing her hair and silhouette, natural skin texture, and realistic fabric physics.
[Shot 1] (00:00.000-00:10.000) Medium full shot at waist-to-chest height capturing her from head to lower legs with generous headroom. Static tripod camera holding a steady frame throughout the clip. From 00:00.000 to 00:03.000, <Subject 1> starts standing relaxed facing the camera, shifts her weight gently onto one leg, and eases into a slow, steady hip sway from side to side while rolling her shoulders smoothly and keeping calm, confident eye contact. From 00:03.000 to 00:07.000, she flows into a continuous fluid figure-eight hip-sway dance, alternating her knees and hips in a natural rhythmic groove as her arms drift gracefully near her waist and torso, with her hair and clothing moving smoothly with the momentum; she briefly angles her torso to a slight three-quarter turn and glances toward the lens with a relaxed subtle smile. From 00:07.000 to 00:10.000, she gently sweeps back toward the front, softens her hip sway into a slower natural rhythm, rests one hand lightly against her hip while blinking naturally, and settles calmly facing the camera with steady breathing.

overall_soundscape:
Quiet indoor room ambience with subtle soft footsteps shifting on a smooth floor, natural rhythmic clothing rustling during her hip-sway dance, and gentle steady breathing.

non_diegetic_music:
N/A
```

### プリセット A：スタジオ・ターン＆ポーズ（1 ショット・BGM なし）

```text
subject_definitions:
<Subject 1> is the woman shown across <Picture 1> (front face close-up), <Picture 2> (front full body), <Picture 3> (side full body), and <Picture 4> (back full body). The exact outfit worn in <Picture 2>, <Picture 3>, and <Picture 4> is the primary clothing reference throughout the video.

summary:
A 10-second full body photorealistic live-action video of <Subject 1> in a bright, seamless modern indoor studio. She faces the camera, pivots smoothly to show her side profile, looks back gently over her shoulder, and returns to a calm front-facing pose while preserving her identity, hairstyle, outfit, and body proportions.

retention_analysis:
<Subject 1> ([Shot 1]): fully_preserved - exact facial identity, hairstyle, bangs, skin tone, body silhouette, and outfit from <Picture 1>, <Picture 2>, <Picture 3>, and <Picture 4> remain consistent across the entire turn and pose.
background: replaced - seamless bright neutral indoor studio with a soft floor shadow, discarding any reference sheet borders, divider lines, or conflicting panel props.

detailed_description:
Photorealistic cinematic live-action studio footage captured with even soft key lighting, gentle rim light defining the hair and shoulder contours, and crisp natural textures on skin and fabric.
[Shot 1] (00:00.000-00:10.000) Full body shot at chest height. Static tripod camera framing <Subject 1> cleanly from head to toe with generous headroom and steady exposure. From 00:00.000 to 00:03.000, <Subject 1> stands facing forward in a relaxed balanced posture, arms resting naturally at her sides, blinking softly with a calm neutral expression and faint breathing motion in her shoulders. From 00:03.000 to 00:07.000, she shifts her weight smoothly and pivots 90 degrees to present her side profile, letting her hair swing lightly before pausing briefly and glancing over her shoulder toward the camera lens. From 00:07.000 to 00:10.000, she rotates fluidly back to face forward, settles her weight naturally onto one leg, and holds a subtle warm smile while her hair and clothing come to rest cleanly.

overall_soundscape:
Quiet minimalist indoor studio room tone with faint subtle footsteps on a smooth matte floor, soft natural fabric rustling as she turns, and gentle steady breathing.

non_diegetic_music:
N/A
```

### プリセット B：室内ライフスタイル・一言セリフあり（2 ショット）

```text
subject_definitions:
<Subject 1> is the woman shown across <Picture 1> (front face close-up), <Picture 2> (front full body), <Picture 3> (side full body), and <Picture 4> (back full body). Her outfit follows <Picture 2> consistently in every frame.

summary:
A 10-second photorealistic live-action video of <Subject 1> standing by a sunlit window in a cozy minimalist room. She gazes outside, turns toward the camera, and delivers a short friendly Japanese greeting as the framing transitions to a closer shot.

retention_analysis:
<Subject 1> ([Shot 1], [Shot 2]): fully_preserved - identical facial features, hair length, bangs, outfit from <Picture 2>, and natural proportions across both shots.
background: replaced - warm sunlit minimalist room with sheer white curtains and wooden flooring, discarding the gray studio background and divider lines from the reference sheet.

detailed_description:
Photorealistic cinematic live-action footage bathed in soft afternoon window light, with natural lens depth of field and realistic skin texture.
[Shot 1] (00:00.000-00:05.000) Medium full shot. Slow smooth dolly in toward <Subject 1> standing beside the sunlit window. She looks softly toward the daylight as a faint breeze moves the sheer curtain, then gently lifts one hand to tuck a strand of hair behind her ear while turning her shoulders and head toward the camera lens.
At 00:05.000, the camera cuts to [Shot 2] (00:05.000-00:10.000) a medium close-up with a static frame. <Subject 1> maintains natural eye contact with a relaxed warm expression, blinks softly, and speaks in a clear, gentle, friendly voice (S1): <d>[Japanese] お疲れさま。少し休憩しようか。</d> After finishing the line, her lips settle into a calm smile with natural subtle breathing.

overall_soundscape:
Soft indoor apartment ambience, faint curtain fabric drifting in a light breeze, subtle clothing rustling during her hand movement, and gentle natural breathing between words.

non_diegetic_music:
A soft, warm solo acoustic piano motif at a slow tempo playing lightly underneath with gentle dynamics and a quiet natural decay at the end.
```

### プリセット C：屋外シネマティック・歩行＆振り返り（1 ショット・BGM あり）

```text
subject_definitions:
<Subject 1> is the woman shown across <Picture 1> (front face close-up), <Picture 2> (front full body), <Picture 3> (side full body), and <Picture 4> (back full body). Maintain the exact outfit shown in <Picture 2> and <Picture 3> throughout the entire clip.

summary:
A 10-second medium full shot photorealistic live-action video of <Subject 1> strolling along a sunlit tree-lined promenade at golden hour, slowing to a stop and turning gently toward the camera as a breeze lifts her hair.

retention_analysis:
<Subject 1> ([Shot 1]): fully_preserved - exact facial identity, hairstyle, outfit from <Picture 2> and <Picture 3>, and body silhouette preserved under outdoor warm lighting.
background: replaced - sunlit urban tree-lined walkway with soft bokeh foliage and warm late-afternoon sky, removing the reference studio background and panel borders.

detailed_description:
Photorealistic cinematic live-action footage shot during golden hour with warm backlighting, soft rim light along hair strands, and shallow natural depth of field.
[Shot 1] (00:00.000-00:10.000) Medium full shot. Smooth steady tracking camera moving alongside and slightly ahead of <Subject 1> before easing to a halt as she stops. From 00:00.000 to 00:04.000, <Subject 1> walks forward calmly at a relaxed pace, arms swinging naturally and hair swaying in step with subtle fabric movement. From 00:04.000 to 00:07.000, she slows down smoothly and turns her body into a three-quarter angle facing the lens as warm sunlight brushes across her cheek and shoulder. From 00:07.000 to 00:10.000, she stands poised looking softly into the camera with natural blinking and a serene slight smile while a gentle breeze lifts loose strands of hair.

overall_soundscape:
Calm outdoor promenade ambience with soft rhythmic footsteps on stone pavement, light breeze rustling tree leaves, distant muted city air, subtle clothing motion, and quiet natural breathing.

non_diegetic_music:
Warm mellow ambient strings paired with delicate soft electric piano chords at a slow relaxed tempo, swelling subtly as she turns toward the camera.
```

---

## 5. LLM で自然文メモを 6 セクションへ変換する指示例

手元メモから素早く作る場合は、ChatGPT / Claude 等へ以下とメモを一緒に渡します。

```text
あなたは MiniMax H3 Ref2VA 公式 6 セクションフォーマットのプロンプト作成者です。
次のルールを厳守して、下の日本語メモを 10 秒動画用の英語プロンプトに変換してください。
- セクション順を固定: subject_definitions / summary / retention_analysis / detailed_description / overall_soundscape / non_diegetic_music
- Mode 4 (1344x832) の対応: <Picture 1>=正面顔アップ, <Picture 2>=正面全身, <Picture 3>=側面全身, <Picture 4>=背面全身
- retention_analysis は fully_preserved / partially_preserved / replaced を使い、スタジオ背景や区切り線の破棄を明記
- detailed_description は [Shot 1] 形式で時系列・1ショット1カメラワークを明記（目安 150〜450語）
- セリフがある場合のみ <d>[Japanese] ...</d> を使い、話者 ID (S1) と声質は <d> の外へ英語で記述
- overall_soundscape は環境音・効果音のみ（セリフ・BGM 重複禁止）
- non_diegetic_music は具体的な楽器・テンポで記述（不要時は N/A）
```

---

## 6. 運用チェックリスト

- [ ] `<Picture 1〜4>` が実際の input 画像サイズ（Mode 4 / Mode 0 / Mode 1）と一致している
- [ ] アップ枠と全身枠の衣装・背景が矛盾する場合は `subject_definitions:` と `retention_analysis:` に優先枠を明記した
- [ ] `overall_soundscape:` にセリフや BGM を書いていない
- [ ] `non_diegetic_music:` に音楽が不要なら `N/A` と書いた
- [ ] 10 秒動画の `L4` 実行注意: 5 秒実測 約 758 秒（`0.56 CU`）のため、10 秒本番は **`A100` / `G4` 優先** を推奨

---

## 7. I2V（`FL2VA`）動的スロット展開テンプレート（`{a|b|c}`）

`scripts/run_i2v_dir.py` はプロンプト内の `{選択肢1|選択肢2|...}` を自動展開します（`|` を含まない `{...}` は保持）。

- `--expand-mode random`（既定）: ジョブごとに各スロットから 1 つ抽選（`--expand-seed` で再現可）
- `--expand-mode cartesian`: 全組み合わせを直積展開（上限 256 件）
- `--expand-mode none`: 展開せずそのまま送信

```text
For the target video, at 0.00 seconds, <Picture 1> is fully referenced as the opening frame.

integrated_multimodal_description:
[Shot 1] (00:00.000-00:10.000) Photorealistic cinematic live-action video with {soft warm indoor lighting|gentle afternoon window light} and a {static tripod camera|very slow dolly in}. Starting seamlessly from <Picture 1>, the adult woman keeps her exact facial features, hairstyle, outfit, and background consistent. From 00:00.000 to 00:03.000, she {shifts her weight gently side to side|takes a relaxed step forward} with {calm eye contact|a subtle warm smile}. From 00:03.000 to 00:07.000, she performs a {slow rhythmic hip-sway dance|smooth graceful sway and light shoulder roll|gentle turn toward a three-quarter angle}, her hair and clothing moving naturally. From 00:07.000 to 00:10.000, she {settles back facing the camera|rests one hand lightly on her hip|holds a gentle confident smile} with natural blinking and steady breathing.

overall_soundscape:
Quiet indoor room ambience with subtle soft footsteps, natural clothing rustling, and gentle steady breathing.

non_diegetic_music:
N/A
```

---

## 8. 参考にした公式資料・解説記事

- MiniMax 公式リポジトリ（`skills/h3-prompt-writing/references/ref-en.txt`）:
  <https://github.com/MiniMax-AI/MiniMax-H3>
- ComfyUI Wiki（MiniMax H3 Ref2VA 6 セクション仕様・`overall_soundscape` / `non_diegetic_music` 分離）
- iPentec（`retention_analysis` における `fully_preserved` マーカーの意味と新動作時の扱い）
- note / Zenn 解説記事（`<d>[Japanese] ...</d>` セリフ構文・話者 ID `(S1)`・タイムコード遷移 `At 00:04.500, the camera cuts to [Shot 2]`・Ref2VA と FL2VA の使い分け）
