#!/usr/bin/env bash
#SBATCH --job-name=edge1-train
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-h100
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=48G
#SBATCH --time=05:30:00
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_lora_20261209_v1/logs/train-%A_%a.out
#SBATCH --array=0-1

set -euo pipefail
export TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
export OPENBLAS_NUM_THREADS=4 OMP_NUM_THREADS=4
project=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
run="$project/DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_lora_20261209_v1"
mkdir -p "$run/logs"
cd "$project"
if [[ "$(uname -m)" == aarch64 ]]; then python_bin=DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python; else python_bin=EvidenceNet/.venv_qwen/bin/python; fi
if [[ "$SLURM_ARRAY_TASK_ID" == 0 ]]; then mode=B; else mode=C; fi
output="$run/arm_${mode}_3ep_fair_seed20261209"
"$python_bin" -u DynamicEdgeGraph/dynamic_retrieval/src/edge1_pair_experiment.py \
  train --mode "$mode" --candidates "$run/prepared/train_candidates.jsonl" \
  --output "$output" --pool-size 24 --negatives 8 --epochs 3 \
  --learning-rate 1e-4 --lora-learning-rate 1e-5 \
  --gradient-accumulation 8 --eval-batch-size 16 --seed 20261209
