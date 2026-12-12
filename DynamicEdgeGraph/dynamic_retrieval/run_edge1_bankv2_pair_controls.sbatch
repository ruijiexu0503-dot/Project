#!/usr/bin/env bash
#SBATCH --job-name=e1-bank-controls
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --array=0-1
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=12
#SBATCH --mem=64G
#SBATCH --time=02:00:00
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_bankv2_structure_v1/logs/control-%A_%a.out

set -euo pipefail
cd /hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
export OMP_NUM_THREADS=4 OPENBLAS_NUM_THREADS=4
pkg=DynamicEdgeGraph/dynamic_retrieval
split_dir="$pkg/runs/pdf_v3_no_bge_document_split_seed20261206_v2"
bank="$split_dir/edge1_hard_negative_bank_v2/train_negative_bank.jsonl"
arms=(none structural)
features="${arms[$SLURM_ARRAY_TASK_ID]}"
out="$split_dir/edge1_bankv2_structure_v1/${features}_seed20261210"
printf '%s  %s\n' 2598f126360d9ee882e8d86138fb74650e976ef48bbb02accd6c2a84cb5c19a6 "$bank" | sha256sum --check
mkdir "$out"
DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python -u "$pkg/src/edge1_pair_experiment.py" train \
  --mode B --joint-model-path EvidenceNet/models/Qwen3-Embedding-4B \
  --candidates "$split_dir/edge1_lora_20261209_v1/prepared/train_candidates.jsonl" --output "$out" \
  --negative-policy bank --negative-bank "$bank" --negatives 8 --pool-size 24 \
  --edge-features "$features" --loss-type listwise --epochs 3 --learning-rate 1e-4 \
  --gradient-accumulation 8 --eval-batch-size 16 --seed 20261210
cd "$out"
sha256sum --check <<'HASHES'
43bb8edbf2209fbac5c12003e0d1d40caedaf8be85c42f34ab08e5eebafabbad  train_negative_draw_epoch_001.jsonl
001bb56a6704f3480726485cf371d43517c598866b6aaee4b5dbcb1bbb2935db  train_negative_draw_epoch_002.jsonl
581b8d245191493aca38a7bb87af13e951add172b2925de0a1c5a509d5dfa236  train_negative_draw_epoch_003.jsonl
HASHES
