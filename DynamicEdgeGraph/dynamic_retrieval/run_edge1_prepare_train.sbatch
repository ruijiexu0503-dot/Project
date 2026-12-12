#!/usr/bin/env bash
#SBATCH --job-name=edge1-prep
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-h100
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=48G
#SBATCH --time=01:30:00
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_lora_20261209_v1/logs/prepare-%j.out

set -euo pipefail
export TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
export OPENBLAS_NUM_THREADS=4 OMP_NUM_THREADS=4
project=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
run="$project/DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_lora_20261209_v1"
mkdir -p "$run/logs" "$run/prepared"
cd "$project"
if [[ "$(uname -m)" == aarch64 ]]; then python_bin=DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python; else python_bin=EvidenceNet/.venv_qwen/bin/python; fi
"$python_bin" -u DynamicEdgeGraph/dynamic_retrieval/src/edge1_pair_experiment.py \
  prepare-train --output "$run/prepared" --batch-size 32
