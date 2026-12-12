#!/usr/bin/env bash
#SBATCH --job-name=v3-qwen35-ranker
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=12
#SBATCH --mem=96G
#SBATCH --time=00:30:00
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/logs/%x-%j.out
#SBATCH --error=DynamicEdgeGraph/dynamic_retrieval/logs/%x-%j.err

set -euo pipefail
project_root=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
split_root="${project_root}/DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2"
dataset_root="${project_root}/DynamicEdgeGraph/datasets/pdf_dataset_v3_golden_qa_20261206"
vectors_root="${project_root}/DynamicEdgeGraph/stage1_candidate_pruning/outputs/pdf_dataset_v3_potential_edges_20261206"
graph="${vectors_root}/graph_no_bge/route_graph_directed.jsonl"
output="${OUTPUT:-${split_root}/training_outcome_plus_qwen35_v1}"

mkdir -p "${project_root}/DynamicEdgeGraph/dynamic_retrieval/logs"
cd "${project_root}"
export OMP_NUM_THREADS="${SLURM_CPUS_PER_TASK}" PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
export PYTHONUNBUFFERED=1 TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1

EvidenceNet/.venv_qwen/bin/python DynamicEdgeGraph/dynamic_retrieval/src/train_gold_frozen_ranker.py \
  --data "${split_root}" \
  --out "${output}" \
  --nodes "${dataset_root}/canonical_nodes.jsonl" \
  --edges "${graph}" \
  --node-vectors "${vectors_root}/models/qwen3_0_6b_dense/view_vectors.npy" \
  --query-vectors "${vectors_root}/query_models/qwen3_0_6b_dense/view_vectors.npy" \
  --all-qa "${dataset_root}/qa_gold_pdf_dataset_v3_modality_rebalanced_2600.jsonl" \
  --preferences "${split_root}/state_reviews_pairwise_qwen35/qwen35_preferences_combined_v1/combined_preferences.jsonl" \
  --epochs 3 --batch-size 64 --seed 17 --dense-k 48