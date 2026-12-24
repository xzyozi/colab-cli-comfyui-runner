#!/usr/bin/env python3
"""ローカル画像フォルダから自動でバッチJSONを生成し、そのまま実行する本実装エントリポイント。"""

from __future__ import annotations

import sys

from colab_cli_comfyui_runner.dir_batch import main

if __name__ == "__main__":
    sys.exit(main())
