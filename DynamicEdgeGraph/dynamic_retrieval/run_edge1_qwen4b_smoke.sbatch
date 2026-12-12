#!/usr/bin/env bash
#SBATCH --job-name=e1-q4b-smoke
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=64G
#SBATCH --time=00:15:00
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_qwen4b_20261210_v1/logs/smoke-%j.out

set -euo pipefail
export TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
export OPENBLAS_NUM_THREADS=4 OMP_NUM_THREADS=4
project=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
run="$project/DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_qwen4b_20261210_v1"
cd "$project"
DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python -u \
  DynamicEdgeGraph/dynamic_retrieval/src/edge1_pair_experiment.py model-smoke \
  --joint-model-path "$project/EvidenceNet/models/Qwen3-Embedding-4B" \
  --output "$run/smoke/model_smoke.json"
