#!/bin/bash
#SBATCH --job-name=v3-b200-runtime
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=dev-gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=32G
#SBATCH --time=01:00:00
#SBATCH --output=DynamicEdgeGraph/stage1_candidate_pruning/logs/pdf_v3_b200_runtime_%j.out
#SBATCH --error=DynamicEdgeGraph/stage1_candidate_pruning/logs/pdf_v3_b200_runtime_%j.err
set -euo pipefail
cd /hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
module purge
module use /software/easybuild/aarch64/modules/all
module load Python/3.13.1-GCCcore-14.2.0 CUDA/13.0.2
VENV="$PWD/DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200"
PYTHON=/software/easybuild/aarch64/software/Python/3.13.1-GCCcore-14.2.0/bin/python
"$PYTHON" -m venv "$VENV"
"$VENV/bin/python" -m pip install --only-binary=:all: torch==2.11.0 transformers==4.57.6 sentencepiece
"$VENV/bin/python" - <<'PY'
import json
import numpy
import torch
import transformers

if not torch.cuda.is_available():
    raise RuntimeError("CUDA is unavailable in the B200 PyTorch runtime")
print(json.dumps({
    "architecture": __import__("platform").machine(),
    "device": torch.cuda.get_device_name(0),
    "torch": torch.__version__,
    "cuda": torch.version.cuda,
    "numpy": numpy.__version__,
    "transformers": transformers.__version__,
}, sort_keys=True))
PY
