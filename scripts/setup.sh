#!/usr/bin/env bash
# Colab VM側 汎用環境復元スクリプト（C-002 / モデル非依存）
# 終了コード 2: Google Drive 上の必須モデル資産が不足 (ERR-SETUP-DRIVE-MISSING)

set -euo pipefail

MODEL_NAME=""
DRIVE_ROOT="ComfyUI"
SETUP_DIR="/tmp/ccr_setup"
ASSETS_FILE=""
STORAGE_MODE="drive"
HF_ASSETS_FILE=""
COMFY_DIR="${COMFY_DIR:-/content/ComfyUI}"
COMFY_PORT="${COMFY_PORT:-8188}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model-name)
      MODEL_NAME="$2"
      shift 2
      ;;
    --drive-root)
      DRIVE_ROOT="$2"
      shift 2
      ;;
    --setup-dir)
      SETUP_DIR="$2"
      shift 2
      ;;
    --assets-file)
      ASSETS_FILE="$2"
      shift 2
      ;;
    --storage-mode)
      STORAGE_MODE="$2"
      shift 2
      ;;
    --hf-assets-file)
      HF_ASSETS_FILE="$2"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

DRIVE_BASE="/content/drive/MyDrive/${DRIVE_ROOT}"

wait_for_drive_path() {
  local target_path="$1"
  local kind="$2"
  local max_wait_sec=60
  local elapsed=0
  local parent_dir
  parent_dir="$(dirname "${target_path}")"

  while (( elapsed < max_wait_sec )); do
    if [[ "${kind}" == "dir" && -d "${target_path}" ]]; then
      return 0
    fi
    if [[ "${kind}" == "any" && -e "${target_path}" ]]; then
      return 0
    fi
    ls -la "${parent_dir}" >/dev/null 2>&1 || true
    sleep 5
    elapsed=$((elapsed + 5))
  done

  if [[ "${kind}" == "dir" && -d "${target_path}" ]]; then
    return 0
  fi
  if [[ "${kind}" == "any" && -e "${target_path}" ]]; then
    return 0
  fi
  return 1
}

download_hf_file() {
  local rel_path="$1"
  local url="$2"
  local min_bytes="${3:-0}"
  local dest="${COMFY_DIR}/${rel_path}"
  local dest_dir
  dest_dir="$(dirname "${dest}")"
  mkdir -p "${dest_dir}"

  if [[ -f "${dest}" ]]; then
    local existing_size
    existing_size="$(stat -c%s "${dest}")"
    if [[ "${existing_size}" -ge "${min_bytes}" ]]; then
      echo "[HF SKIP] Already present (${existing_size} bytes): ${rel_path}" >&2
      return 0
    fi
  fi

  local curl_args=(-fL --retry 10 --retry-delay 5 --retry-all-errors -C - -o "${dest}.part" "${url}")
  if [[ -n "${HF_TOKEN:-}" ]]; then
    curl_args=(-H "Authorization: Bearer ${HF_TOKEN}" "${curl_args[@]}")
  fi

  local attempt=1
  local max_attempts=5
  while (( attempt <= max_attempts )); do
    echo "[HF DOWNLOAD] (${attempt}/${max_attempts}) ${rel_path}" >&2
    if curl "${curl_args[@]}"; then
      mv -f "${dest}.part" "${dest}"
      local final_size
      final_size="$(stat -c%s "${dest}")"
      if [[ "${final_size}" -ge "${min_bytes}" ]]; then
        echo "[HF OK] ${rel_path} (${final_size} bytes)" >&2
        return 0
      fi
      echo "[HF ERROR] File too small (${final_size} < ${min_bytes}): ${rel_path}" >&2
    fi
    attempt=$((attempt + 1))
    if (( attempt <= max_attempts )); then
      sleep 10
    fi
  done
  echo "[HF ERROR] Failed to download after ${max_attempts} attempts: ${rel_path}" >&2
  return 1
}

if [[ "${STORAGE_MODE}" == "drive" ]]; then
  if [[ ! -d "/content/drive/MyDrive" ]]; then
    echo "Google Drive is not mounted at /content/drive/MyDrive" >&2
    exit 2
  fi

  if ! wait_for_drive_path "${DRIVE_BASE}" "dir"; then
    echo "Drive root directory not found: ${DRIVE_BASE}" >&2
    exit 2
  fi

  if [[ -n "${ASSETS_FILE}" && -f "${ASSETS_FILE}" ]]; then
    while IFS= read -r rel_asset || [[ -n "${rel_asset}" ]]; do
      rel_asset="${rel_asset%$'\r'}"
      [[ -z "${rel_asset}" || "${rel_asset}" =~ ^# ]] && continue
      if ! wait_for_drive_path "${DRIVE_BASE}/${rel_asset}" "any"; then
        echo "Required Drive asset missing: ${DRIVE_BASE}/${rel_asset}" >&2
        exit 2
      fi
    done < "${ASSETS_FILE}"
  fi
elif [[ "${STORAGE_MODE}" == "hf" ]]; then
  echo "[HF MODE] Skipping Google Drive mount checks." >&2
else
  echo "Unknown storage mode: ${STORAGE_MODE}" >&2
  exit 1
fi

# uv と comfy-cli による高速構築
if ! command -v uv >/dev/null 2>&1; then
  pip install -q uv
fi
if ! command -v comfy >/dev/null 2>&1; then
  uv pip install --system -q comfy-cli
fi

if [[ ! -d "${COMFY_DIR}" ]]; then
  if ! comfy --skip-prompt --workspace="${COMFY_DIR}" install --nvidia --fast-deps; then
    rm -rf "${COMFY_DIR}"
    git clone --depth 1 https://github.com/Comfy-Org/ComfyUI.git "${COMFY_DIR}"
    uv pip install --system -q -r "${COMFY_DIR}/requirements.txt"
  fi
fi

# モデル固有の追加 Python 依存適用（workflows/<model_name>/requirements.txt）
if [[ -f "${SETUP_DIR}/requirements.txt" ]]; then
  uv pip install --system -q -r "${SETUP_DIR}/requirements.txt"
fi

# モデル固有のカスタムノード導入（workflows/<model_name>/nodes.txt）
if [[ -f "${SETUP_DIR}/nodes.txt" ]]; then
  mkdir -p "${COMFY_DIR}/custom_nodes"
  while IFS= read -r repo_url || [[ -n "${repo_url}" ]]; do
    repo_url="${repo_url%$'\r'}"
    [[ -z "${repo_url}" || "${repo_url}" =~ ^# ]] && continue
    repo_name="$(basename "${repo_url}" .git)"
    target_node_dir="${COMFY_DIR}/custom_nodes/${repo_name}"
    if [[ ! -d "${target_node_dir}" ]]; then
      git clone --depth 1 "${repo_url}" "${target_node_dir}"
    fi
    if [[ -f "${target_node_dir}/requirements.txt" ]]; then
      uv pip install --system -q -r "${target_node_dir}/requirements.txt"
    fi
  done < "${SETUP_DIR}/nodes.txt"
fi

# モデル・入出力ディレクトリ構築
mkdir -p "${COMFY_DIR}/models" "${COMFY_DIR}/input" "${COMFY_DIR}/output"
if [[ "${STORAGE_MODE}" == "drive" ]]; then
  for subdir in diffusion_models text_encoders vae loras embeddings; do
    if [[ -d "${DRIVE_BASE}/models/${subdir}" ]]; then
      rm -rf "${COMFY_DIR}/models/${subdir}"
      ln -sfn "${DRIVE_BASE}/models/${subdir}" "${COMFY_DIR}/models/${subdir}"
    fi
  done

  mkdir -p "${DRIVE_BASE}/output"
  rm -rf "${COMFY_DIR}/output"
  ln -sfn "${DRIVE_BASE}/output" "${COMFY_DIR}/output"

  if [[ -d "${DRIVE_BASE}/input" ]]; then
    rm -rf "${COMFY_DIR}/input/drive_assets"
    ln -sfn "${DRIVE_BASE}/input" "${COMFY_DIR}/input/drive_assets"
  fi
else
  if [[ -n "${HF_ASSETS_FILE}" && -f "${HF_ASSETS_FILE}" ]]; then
    while IFS=$'\t' read -r rel_path url min_bytes || [[ -n "${rel_path}" ]]; do
      rel_path="${rel_path%$'\r'}"
      url="${url%$'\r'}"
      min_bytes="${min_bytes%$'\r'}"
      [[ -z "${rel_path}" || "${rel_path}" =~ ^# ]] && continue
      download_hf_file "${rel_path}" "${url}" "${min_bytes:-0}"
    done < "${HF_ASSETS_FILE}"
  else
    echo "HF storage mode requires --hf-assets-file with at least one model." >&2
    exit 1
  fi
fi

# 既にポート待ち受け中であれば再起動せず維持、未起動ならバックグラウンド起動（sshdから切り離し）
if ! pgrep -f "main.py.*--port ${COMFY_PORT}" >/dev/null 2>&1; then
  if command -v setsid >/dev/null 2>&1; then
    setsid -f python3 "${COMFY_DIR}/main.py" --listen 127.0.0.1 --port "${COMFY_PORT}" \
      > /tmp/comfyui.log 2>&1 < /dev/null
  else
    nohup python3 "${COMFY_DIR}/main.py" --listen 127.0.0.1 --port "${COMFY_PORT}" \
      > /tmp/comfyui.log 2>&1 < /dev/null &
  fi
fi

echo "Setup complete for model=${MODEL_NAME}"
