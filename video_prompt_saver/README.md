# Video Prompt Manager (Local File System)

`prompt_saver` の設計をベースにした、**動画生成AI（MiniMax H3 / LTX-2.3 等）向けのローカル完結型プロンプト＆動画管理UI** です。  
外部サーバーやデータベースは不要で、`video_prompt_saver.html` を Chrome / Edge で開くだけで動作します。

---

## 主な特徴

- **完全ローカル完結**: File System Access API でローカルフォルダ（`data/prompts.json`, `data/videos/`, `data/prompts/`）を直接読み書き
  - ※ フォルダ未接続でも「お試しモード（`localStorage` 保存）」で即座に編集・テンプレート・スロット展開を利用可能
- **動画モデル別 構造化エディタ（セクション ⇄ 生テキスト双方向同期）**:
  - **MiniMax H3 Ref2VA**: 公式 6 セクション（`subject_definitions` / `summary` / `retention_analysis` / `detailed_description` / `overall_soundscape` / `non_diegetic_music`）
  - **MiniMax H3 I2V (FL2VA)**: `alignment` / `integrated_multimodal_description` / `overall_soundscape` / `non_diegetic_music`
  - **LTX-2.3**: `positive` / `negative`（fps / frames / duration_sec メタ管理付き）
  - **その他**: 自由形式テキスト
- **プロンプト自動補完（2 通り）**:
  - **ワンクリック補完チップ**: 各セクション上部にカメラ・構文・タイムライン・セリフ `<d>`・`{a|b}` スロット・`fully_preserved` / `replaced` / `N/A` などの定型チップを配置（オフラインでも動作）
  - **AI 自動補完・構造化（ローカル Ollama 連携）**: 日本語メモから現在のモデル形式（Ref2VA 公式 6 セクション / I2V 4 セクション / LTX-2.3）へ自動生成し全セクション欄へ反映（`{a|b}` 動的スロット生成 ON/OFF 対応）
  - ※ `file://` から直接 Ollama を呼ぶ場合は環境変数 `OLLAMA_ORIGINS=*` を設定して起動してください
- **`{a|b|c}` 動的スロット展開プレビュー**:
  - `colab-cli-comfyui-runner` の `scripts/run_i2v_dir.py` と互換の `{選択肢1|選択肢2}` 構文を自動検出
  - 直積パターン数の表示、ランダム 1 件抽選プレビュー、展開結果コピー
- **`.txt` 書き出し（`--prompts-dir` / `--prompt-file` 連携）**:
  - 個別ダウンロード、または接続フォルダの `data/prompts/` へ一括書き出し
- **別画面「バッチ処理」タブ**:
  - 対象プロンプト複数選択 × 対象画像フォルダ自動読込（Chrome/Edge）× `repeats` / `loop_order` / `expand_mode`（`random` / `cartesian` / `none`）× GPU プロファイル切替
  - 展開ジョブ一覧プレビュー（`dir_batch.py` 互換 `job_id`、推定所要時間・CU、`max_batch_duration_sec` 超過警告）
  - **キュー末尾に追加 / 先頭に優先追加**（VM接続待ち・別バッチ実行中でも `409` にならず連続投入可能）
  - `BatchSpec schema_version: "1.0"` JSON ダウンロード＆PowerShell 実行コマンド自動生成・コピー
- **別画面「キュー」タブ（ComfyUIライクな永続キュー）**:
  - `data/queue.json`（Git管理外）へ原子書き込みで永続化され、バックグラウンドワーカーが `state/active_batch.lock` を尊重しつつ直列ディスパッチ
  - 状態別サマリ（待機中 / 接続待ち / 実行中 / 完了 / 失敗）、上下並び替え、キャンセル、失敗・キャンセル済みの再投入、自動消化の一時停止/再開、完了済みクリア
  - **画面からのキュー設定**: 自動ディスパッチ、接続待ち無限リトライ既定値、失敗時挙動（`continue` / `pause`）、キュー上限件数、確認間隔、既定ストレージ（`hf` / `drive`）、再試行間隔、既定 GPU プロファイル順、既定出力フォルダ
- **動画 / サムネイル管理**:
  - `.mp4` / `.webm` / `.mov` / `.png` / `.jpg` / `.webp` の登録・再生・モーダル表示（`←` / `→` / `Esc` 操作対応）
  - `.prompt.txt` サイドカーファイルの同時ドロップまたは読込による自動反映
- **テンプレート管理・複製**:
  - 内蔵テンプレート（Ref2VA 6 セクション / I2V 動的スロット / LTX-2.3）＋カスタムテンプレート保存（`localStorage`）
  - 既存エントリのワンクリック複製（バリエーション作成に便利）
- **UI/UX**: ダークモード対応、IndexedDB による「前回を開く」ワンクリック再接続、検索（タイトル / 本文 / タグ）、ソート

---

## 動作要件・起動方法

- **推奨ブラウザ**: Google Chrome 86+ / Microsoft Edge 86+（File System Access API 対応）
- **通常起動（ファイル管理・JSON生成のみ）**: `video_prompt_saver.html` を Chrome / Edge で開く
- **サーバー付き起動（UI から dry-run・PowerShell 実行・ログ閲覧まで使う場合）**:
  ```powershell
  pwsh -NoProfile -File "C:\Users\xzyoi\Desktop\code tmp\video_prompt_saver\start_ui.ps1"
  ```
  - Python 標準ライブラリのみで動作し、`127.0.0.1:8787` にのみバインドします。
- **初回接続**: 上部の **「フォルダを選択」** から本フォルダ（または管理用フォルダ）を選択

---

## ディレクトリ構成

```text
video_prompt_saver/
├── video_prompt_saver.html   # アプリ本体（単一HTML）
├── README.md
└── data/
    ├── prompts.json          # プロンプト正本データ（Git管理外）
    ├── videos/               # 動画・サムネイル保存先（Git管理外）
    └── prompts/              # 一括書き出し .txt 出力先（Git管理外）
```

## `colab-cli-comfyui-runner` との連携例

1. 本 UI の **「`prompts/` へ `.txt` 一括書き出し」**（またはカードの **「`.txt` 保存」**）を実行
2. そのまま `scripts/run_i2v_dir.py` の `--prompts-dir` / `--prompt-file` に渡す

```powershell
uv --directory "C:\Users\xzyoi\Desktop\python\colab-cli-comfyui-runner" run --no-sync python scripts/run_i2v_dir.py `
  --input-dir "<画像フォルダ>" `
  --prompts-dir "C:\Users\xzyoi\Desktop\code tmp\video_prompt_saver\data\prompts" `
  --expand-mode random --repeats 2
```
