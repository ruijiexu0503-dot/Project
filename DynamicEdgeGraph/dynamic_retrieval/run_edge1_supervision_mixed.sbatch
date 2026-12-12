#!/usr/bin/env bash
#SBATCH --job-name=e1-mixed
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=12
#SBATCH --mem=64G
#SBATCH --time=03:00:00
#SBATCH --array=0-1
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_qwen4b_supervision_v1/logs/mixed-%A_%a.out

set -euo pipefail
export TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
export OPENBLAS_NUM_THREADS=4 OMP_NUM_THREADS=4
project=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
parent="$project/DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2"
run="$parent/edge1_qwen4b_supervision_v1"
if [[ "$SLURM_ARRAY_TASK_ID" == 0 ]]; then
  loss=pairwise
  output=B_mixed_pairwise_seed20261210
else
  loss=listwise
  output=B_mixed_listwise_seed20261210
fi
cd "$project"
DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python -u \
  DynamicEdgeGraph/dynamic_retrieval/src/edge1_pair_experiment.py train \
  --mode B --joint-model-path "$project/EvidenceNet/models/Qwen3-Embedding-4B" \
  --candidates "$parent/edge1_lora_20261209_v1/prepared/train_candidates.jsonl" \
  --output "$run/$output" \
  --loss-type "$loss" --negative-policy mixed --negative-manifest "$run/mixed_negative_manifest.jsonl" \
  --pool-size 24 --negatives 8 --epochs 3 --learning-rate 1e-4 \
  --gradient-accumulation 8 --eval-batch-size 16 --seed 20261210
