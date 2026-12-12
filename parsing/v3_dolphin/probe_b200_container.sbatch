#!/bin/bash
#SBATCH --job-name=v3-b200-container
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=4
#SBATCH --mem=32G
#SBATCH --time=00:30:00
#SBATCH --output=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/logs/b200-container-%j.out
#SBATCH --error=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/logs/b200-container-%j.err

set -euo pipefail
PROJECT_ROOT=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
export APPTAINER_CACHEDIR="${PROJECT_ROOT}/parsing/runs/pdf_dataset_v3_dolphin_v2_20261204_smoke/apptainer_cache"
export APPTAINER_TMPDIR="/tmp/${USER}/v3-dolphin-apptainer-${SLURM_JOB_ID}"
mkdir -p "${APPTAINER_CACHEDIR}" "${APPTAINER_TMPDIR}"
trap 'rm -rf "${APPTAINER_TMPDIR}"' EXIT

apptainer exec --nv docker://nvcr.io/nvidia/pytorch:25.11-py3 python - <<'PY'
import platform
import torch

print("architecture", platform.machine())
print("torch", torch.__version__)
print("cuda_runtime", torch.version.cuda)
print("cuda_available", torch.cuda.is_available())
print("gpu", torch.cuda.get_device_name(0) if torch.cuda.is_available() else None)
print("gpu_memory", torch.cuda.get_device_properties(0).total_memory if torch.cuda.is_available() else 0)
PY
