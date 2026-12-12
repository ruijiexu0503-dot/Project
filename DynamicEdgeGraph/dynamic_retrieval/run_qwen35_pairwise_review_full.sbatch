#!/usr/bin/env bash
#SBATCH --job-name=v3-qwen35-pair-full
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=dev-gpu-h100
#SBATCH --gres=gpu:2
#SBATCH --cpus-per-task=16
#SBATCH --mem=192G
#SBATCH --time=02:30:00
#SBATCH --array=0-3%2
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/logs/%x-%A_%a.out
#SBATCH --error=DynamicEdgeGraph/dynamic_retrieval/logs/%x-%A_%a.err

set -euo pipefail
project_root=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
split_root="${project_root}/DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2"
dataset_root="${project_root}/DynamicEdgeGraph/datasets/pdf_dataset_v3_golden_qa_20261206"
candidates="${CANDIDATES:-${split_root}/supervision_audit_nonempty_candidates_v2/state_review_candidates_unlabelled.jsonl}"
shard_size=144
total_pairs=575
start=$((SLURM_ARRAY_TASK_ID * shard_size))
count=${shard_size}
if (( start + count > total_pairs )); then
  count=$((total_pairs - start))
fi
output="${OUTPUT_DIR:-${split_root}/state_reviews_pairwise_qwen35}/shard_${SLURM_ARRAY_TASK_ID}.jsonl"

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