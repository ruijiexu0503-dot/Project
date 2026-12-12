#!/bin/bash
#SBATCH --job-name=v3-state-vlm-smoke
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-h100
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=80G
#SBATCH --time=00:30:00
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/logs/v3-state-vlm-smoke-%j.out
#SBATCH --error=DynamicEdgeGraph/dynamic_retrieval/logs/v3-state-vlm-smoke-%j.err
set -euo pipefail
cd /hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
export TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 PYTHONUNBUFFERED=1
BASE=DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2
parsing/.venv_vlm/bin/python DynamicEdgeGraph/dynamic_retrieval/src/review_state_candidates_vlm.py \
  --candidates "$BASE/supervision_audit_v1/state_review_candidates_unlabelled.jsonl" \
  --train "$BASE/train.jsonl" \
  --canonical DynamicEdgeGraph/datasets/pdf_dataset_v3_golden_qa_20261206/canonical_nodes.jsonl \
  --model external/models/Qwen2.5-VL-7B-Instruct \
  --output "$BASE/state_reviews_vlm_qwen25_7b/smoke_8.jsonl" --start 0 --count 8
