#!/bin/bash
set -euo pipefail

PROJECT_ROOT="${PROJECT_ROOT:-/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project}"
RUNTIME_SITE="${RUNTIME_SITE:-${PROJECT_ROOT}/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/arm_runtime/site-packages}"
export APPTAINER_CACHEDIR="${PROJECT_ROOT}/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/apptainer_cache"
export RUNTIME_SITE

mkdir -p "${APPTAINER_CACHEDIR}" "/tmp/${USER}"
job_token="${SLURM_JOB_ID:-$$}"
export APPTAINER_TMPDIR
APPTAINER_TMPDIR="$(mktemp -d "/tmp/${USER}/v3-dolphin-${job_token}.XXXXXX")"
trap 'rm -rf -- "${APPTAINER_TMPDIR}"' EXIT

apptainer exec \
  --nv \
  --bind "${PROJECT_ROOT}:${PROJECT_ROOT}" \
  --pwd "${PROJECT_ROOT}" \
  --env "PYTHONPATH=${RUNTIME_SITE}" \
  --env PYTHONNOUSERSITE=1 \
  --env HF_HUB_OFFLINE=1 \
  docker://nvcr.io/nvidia/pytorch:25.11-py3 \
  "$@"
