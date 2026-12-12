#!/bin/bash
#SBATCH --job-name=v3-dolphin-full
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=64G
#SBATCH --time=04:00:00
#SBATCH --output=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204/logs/full-%A_%a.out
#SBATCH --error=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204/logs/full-%A_%a.err

set -euo pipefail
PROJECT_ROOT=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
RUN_ROOT="${PROJECT_ROOT}/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204"
cd "${PROJECT_ROOT}"
export RUNTIME_SITE="${PROJECT_ROOT}/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/arm_runtime/site-packages"
RUNTIME_MARKER="${PROJECT_ROOT}/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/arm_runtime/.ready"
REQUIREMENTS="${PROJECT_ROOT}/parsing/v3_dolphin/arm-requirements.txt"
OVERLAY_REQUIREMENTS="${PROJECT_ROOT}/parsing/v3_dolphin/arm-overlay-requirements.txt"

if [[ -z "${SLURM_ARRAY_TASK_ID:-}" ]]; then
  echo "Submit through parsing/v3_dolphin/submit_full.sh" >&2
  exit 2
fi
requirements_sha256="$(sha256sum "${REQUIREMENTS}" "${OVERLAY_REQUIREMENTS}" | sha256sum | cut -d' ' -f1)"
if [[ ! -f "${RUNTIME_MARKER}" ]] || [[ "$(<"${RUNTIME_MARKER}")" != "${requirements_sha256}" ]] \
  || [[ ! -d "${RUNTIME_SITE}" ]]; then
  echo "ARM container runtime is missing or stale; submit and validate smoke.sbatch first" >&2
  exit 3
fi

nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
bash parsing/v3_dolphin/container_exec.sh python \
  parsing/v3_dolphin/parse_document.py \
  --run-root "${RUN_ROOT}" \
  --array-index "${SLURM_ARRAY_TASK_ID}"
