#!/usr/bin/env bash
#SBATCH --job-name=e1-ep-cache
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=6
#SBATCH --mem=48G
#SBATCH --time=00:45:00
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_bankv2_endpoints_v1/logs/cache-%j.out

set -euo pipefail
cd /hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
export OMP_NUM_THREADS=4 OPENBLAS_NUM_THREADS=4
pkg=DynamicEdgeGraph/dynamic_retrieval
run="$pkg/runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_bankv2_endpoints_v1"
DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python -u "$pkg/src/cache_edge1_endpoints.py" \
  --output "$run/cache" --batch-size 24
