#!/usr/bin/env bash
#SBATCH --job-name=e1-ep-head
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=cpu
#SBATCH --array=0-2
#SBATCH --cpus-per-task=4
#SBATCH --mem=12G
#SBATCH --time=00:45:00
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_bankv2_endpoints_v1/logs/head-%A_%a.out

set -euo pipefail
cd /hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
export OMP_NUM_THREADS=4 MKL_NUM_THREADS=4 OPENBLAS_NUM_THREADS=4
pkg=DynamicEdgeGraph/dynamic_retrieval
split_dir="$pkg/runs/pdf_v3_no_bge_document_split_seed20261206_v2"
run="$split_dir/edge1_bankv2_endpoints_v1"
heads=(additive bilinear maxpool)
head="${heads[$SLURM_ARRAY_TASK_ID]}"
printf '%s  %s\n' 2598f126360d9ee882e8d86138fb74650e976ef48bbb02accd6c2a84cb5c19a6 \
  "$split_dir/edge1_hard_negative_bank_v2/train_negative_bank.jsonl" | sha256sum --check
.venv-magazine-exp1/bin/python -u "$pkg/src/train_edge1_endpoint_heads.py" \
  --head "$head" --cache "$run/cache" --seed 20261210 --device cpu \
  --output "$run/${head}_seed20261210"
cd "$run/${head}_seed20261210"
sha256sum --check <<'HASHES'
43bb8edbf2209fbac5c12003e0d1d40caedaf8be85c42f34ab08e5eebafabbad  train_negative_draw_epoch_001.jsonl
001bb56a6704f3480726485cf371d43517c598866b6aaee4b5dbcb1bbb2935db  train_negative_draw_epoch_002.jsonl
581b8d245191493aca38a7bb87af13e951add172b2925de0a1c5a509d5dfa236  train_negative_draw_epoch_003.jsonl
HASHES
