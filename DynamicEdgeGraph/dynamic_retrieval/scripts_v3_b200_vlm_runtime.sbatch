#!/bin/bash
#SBATCH --job-name=v3-b200-vlm-env
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=4
#SBATCH --mem=32G
#SBATCH --time=00:20:00
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/logs/v3-b200-vlm-env-%j.out
#SBATCH --error=DynamicEdgeGraph/dynamic_retrieval/logs/v3-b200-vlm-env-%j.err
set -euo pipefail
cd /hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
module purge
module use /software/easybuild/aarch64/modules/all
module load Python/3.13.1-GCCcore-14.2.0 CUDA/13.0.2
PYTHON=DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python
"$PYTHON" -m pip install --upgrade Pillow qwen-vl-utils
"$PYTHON" -c 'import PIL,qwen_vl_utils,torch,transformers; print(PIL.__version__,torch.__version__,transformers.__version__,torch.cuda.is_available())'
