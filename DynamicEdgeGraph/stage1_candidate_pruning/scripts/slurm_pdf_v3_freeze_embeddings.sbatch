#!/bin/bash
#SBATCH --job-name=v3-node-embeddings
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=96G
#SBATCH --time=08:00:00
#SBATCH --array=0-4%1
#SBATCH --requeue
#SBATCH --output=DynamicEdgeGraph/stage1_candidate_pruning/logs/pdf_v3_embeddings_%A_%a.out
#SBATCH --error=DynamicEdgeGraph/stage1_candidate_pruning/logs/pdf_v3_embeddings_%A_%a.err
set -euo pipefail
cd /hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
module purge
module use /software/easybuild/aarch64/modules/all
module load Python/3.13.1-GCCcore-14.2.0 CUDA/13.0.2
PYTHON=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python
RUN=DynamicEdgeGraph/stage1_candidate_pruning/outputs/pdf_dataset_v3_potential_edges_20261206
TOTAL=32202
ROUTES=(qwen3_0_6b_dense gte_qwen2_1_5b_dense bge_en_icl_dense mxbai_dense gte_large_dense)
CHUNKS=(10000 5000 5000 10000 10000)
ROUTE=${ROUTES[$SLURM_ARRAY_TASK_ID]}
CHUNK=${CHUNKS[$SLURM_ARRAY_TASK_ID]}

for ((START=0; START<TOTAL; START+=CHUNK)); do
  END=$((START + CHUNK))
  if [ "$END" -gt "$TOTAL" ]; then END=$TOTAL; fi
  echo "route=$ROUTE range=[$START,$END)"
  "$PYTHON" -m DynamicEdgeGraph.stage1_candidate_pruning.src.vldocir_freeze_embeddings \
    --views "$RUN/inputs/retrieval_views.jsonl" --output "$RUN/models" \
    --route "$ROUTE" --device cuda --start "$START" --end "$END"
done

"$PYTHON" -m DynamicEdgeGraph.stage1_candidate_pruning.src.vldocir_merge_embedding_shards \
  --model-dir "$RUN/models/$ROUTE" --expected-views "$TOTAL"

if [ "$ROUTE" = "qwen3_0_6b_dense" ]; then
  "$PYTHON" -m DynamicEdgeGraph.stage1_candidate_pruning.src.vldocir_freeze_embeddings \
    --views "$RUN/inputs/query_views.jsonl" --output "$RUN/query_models" \
    --route qwen3_0_6b_dense --device cuda
fi
