#!/bin/bash
#SBATCH --job-name=v3-dolphin-smoke
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=64G
#SBATCH --time=01:00:00
#SBATCH --output=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/logs/smoke-%j.out
#SBATCH --error=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/logs/smoke-%j.err

set -euo pipefail
PROJECT_ROOT=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
RUN_ROOT="${RUN_ROOT:-${PROJECT_ROOT}/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke}"
RUNTIME_ROOT="${RUN_ROOT}/arm_runtime"
export RUNTIME_SITE="${RUNTIME_ROOT}/site-packages"
RUNTIME_MARKER="${RUNTIME_ROOT}/.ready"
REQUIREMENTS="${PROJECT_ROOT}/parsing/v3_dolphin/arm-requirements.txt"
OVERLAY_REQUIREMENTS="${PROJECT_ROOT}/parsing/v3_dolphin/arm-overlay-requirements.txt"
cd "${PROJECT_ROOT}"

nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
mkdir -p "${RUNTIME_SITE}"
requirements_sha256="$(sha256sum "${REQUIREMENTS}" "${OVERLAY_REQUIREMENTS}" | sha256sum | cut -d' ' -f1)"
runtime_sha256=""
if [[ -f "${RUNTIME_MARKER}" ]]; then
  runtime_sha256="$(<"${RUNTIME_MARKER}")"
fi
if [[ "${runtime_sha256}" != "${requirements_sha256}" ]]; then
  bash parsing/v3_dolphin/container_exec.sh python -m pip install \
    --disable-pip-version-check \
    --no-cache-dir \
    --upgrade \
    --target "${RUNTIME_SITE}" \
    -r "${REQUIREMENTS}"
  bash parsing/v3_dolphin/container_exec.sh python -m pip install \
    --disable-pip-version-check \
    --no-cache-dir \
    --no-deps \
    --upgrade \
    --target "${RUNTIME_SITE}" \
    -r "${OVERLAY_REQUIREMENTS}"
  bash parsing/v3_dolphin/container_exec.sh python - <<'PY'
import platform
import torch
import cv2
import pymupdf
import transformers
from accelerate import init_empty_weights
from PIL import Image
from qwen_vl_utils import process_vision_info

assert platform.machine() == "aarch64", platform.machine()
assert torch.cuda.is_available(), "CUDA is not available"
assert torch.cuda.get_device_name(0).startswith("NVIDIA"), torch.cuda.get_device_name(0)
print("architecture", platform.machine())
print("torch", torch.__version__)
print("transformers", transformers.__version__)
print("accelerate", init_empty_weights.__module__)
print("pymupdf", pymupdf.version)
print("opencv", cv2.__version__)
print("gpu", torch.cuda.get_device_name(0))
PY
  printf '%s\n' "${requirements_sha256}" > "${RUNTIME_MARKER}"
fi

bash parsing/v3_dolphin/container_exec.sh python \
  parsing/v3_dolphin/parse_document.py \
  --run-root "${RUN_ROOT}" \
  --array-index "${SMOKE_INDEX:-0}" \
  --max-pages "${SMOKE_PAGES:-3}"
bash parsing/v3_dolphin/container_exec.sh python \
  parsing/v3_dolphin/validate_run.py \
  --run-root "${RUN_ROOT}" --allow-partial
