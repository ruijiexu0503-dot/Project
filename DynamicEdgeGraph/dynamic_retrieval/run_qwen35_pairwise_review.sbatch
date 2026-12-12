#!/usr/bin/env bash
#SBATCH --job-name=v3-qwen35-pair
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=dev-gpu-h100
#SBATCH --gres=gpu:2
#SBATCH --cpus-per-task=16
#SBATCH --mem=192G
#SBATCH --time=00:14:30
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/logs/%x-%j.out
#SBATCH --error=DynamicEdgeGraph/dynamic_retrieval/logs/%x-%j.err

set -euo pipefail
project_root=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
split_root="${project_root}/DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2"
dataset_root="${project_root}/DynamicEdgeGraph/datasets/pdf_dataset_v3_golden_qa_20261206"
candidates="${CANDIDATES:-${split_root}/supervision_audit_nonempty_candidates_v2/state_review_candidates_unlabelled.jsonl}"
output="${OUTPUT:-${split_root}/state_reviews_pairwise_qwen35/nonempty_smoke.jsonl}"
start="${START:-0}"
count="${COUNT:-8}"
mkdir -p "$(dirname "${output}")" "${project_root}/DynamicEdgeGraph/dynamic_retrieval/logs"
cd "${project_root}"
export TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false PYTHONUNBUFFERED=1

nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
"${project_root}/EvidenceNet/.venv_qwen/bin/python" \
  DynamicEdgeGraph/dynamic_retrieval/src/review_state_candidate_pairs_qwen35.py \
  --candidates "${candidates}" \
  --train "${split_root}/train.jsonl" \
  --canonical "${dataset_root}/canonical_nodes.jsonl" \
  --model "${project_root}/external/models/Qwen3.5-35B-A3B" \
  --output "${output}" --start "${start}" --count "${count}"
