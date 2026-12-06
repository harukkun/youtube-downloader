#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
# Everything stays beside the project (same disk): the venv, uv's Python/cache, pip's cache and the
# Whisper models (.asr-cache/huggingface, which cooking_audio/asr.py passes to the worker as HF_HOME).
CACHE="$PWD/.asr-cache"
export UV_PYTHON_INSTALL_DIR="$CACHE/uv-python" UV_CACHE_DIR="$CACHE/uv-cache" PIP_CACHE_DIR="$CACHE/pip"
export HF_HOME="${COOKING_ASR_MODELS:-$CACHE/huggingface}"
mkdir -p "$CACHE"
# MLX Whisper needs Python 3.11. Use the system python3.11 when present, otherwise let uv fetch one.
if command -v python3.11 >/dev/null 2>&1; then
  python3.11 -m venv .venv-asr
  .venv-asr/bin/python -m pip install 'mlx-whisper==0.4.3'
elif command -v uv >/dev/null 2>&1; then
  uv venv --python 3.11 .venv-asr
  uv pip install --python .venv-asr/bin/python 'mlx-whisper==0.4.3'
else
  printf '%s\n' 'Python 3.11이 필요합니다. brew install python@3.11 또는 brew install uv 후 다시 실행해주세요.' >&2
  exit 1
fi
# Pre-download models so the first job does not stall: small (조리 대사), large-v3-turbo (자막 검수, 약 1.6GB).
for model in ${COOKING_ASR_PRELOAD:-mlx-community/whisper-small-mlx mlx-community/whisper-large-v3-turbo}; do
  printf '%s\n' "모델 내려받는 중: $model"
  .venv-asr/bin/python -c "import sys; from huggingface_hub import snapshot_download; snapshot_download(sys.argv[1])" "$model"
done
printf '%s\n' "음성 인식 환경 준비 완료. 모델 위치: $HF_HOME"
