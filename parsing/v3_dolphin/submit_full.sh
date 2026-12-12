#!/bin/bash
set -euo pipefail

PROJECT_ROOT="${PROJECT_ROOT:-/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project}"
RUN_ROOT="${PROJECT_ROOT}/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204"
cd "${PROJECT_ROOT}"

if [[ -z "${SMOKE_JOB_ID:-}" ]]; then
  echo "Set SMOKE_JOB_ID to the successful ARM Dolphin smoke job before submitting" >&2
  exit 2
fi

mkdir -p "${RUN_ROOT}/logs"
first_job="$(sbatch --parsable --dependency="afterok:${SMOKE_JOB_ID}" --array=0-82%8 \
  parsing/v3_dolphin/full.sbatch)"
dispatcher_job="$(sbatch --parsable \
  --dependency="afterok:${SMOKE_JOB_ID},afterany:${first_job}" \
  parsing/v3_dolphin/dispatch_second_half.sbatch)"

printf 'first_array_job_id=%s\n' "${first_job}"
printf 'second_half_dispatcher_job_id=%s\n' "${dispatcher_job}"
printf 'second array job ID will be recorded in logs/dispatch-%s.out\n' "${dispatcher_job}"
