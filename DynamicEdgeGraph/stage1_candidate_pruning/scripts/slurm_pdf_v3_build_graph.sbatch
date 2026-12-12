#!/bin/bash
#SBATCH --job-name=v3-route-graph
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=cpu
#SBATCH --cpus-per-task=32
#SBATCH --mem=192G
#SBATCH --time=24:00:00
#SBATCH --requeue
#SBATCH --output=DynamicEdgeGraph/stage1_candidate_pruning/logs/pdf_v3_route_graph_%j.out
#SBATCH --error=DynamicEdgeGraph/stage1_candidate_pruning/logs/pdf_v3_route_graph_%j.err
set -euo pipefail
cd /hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
ANN_PYTHON=/usr/bin/python3.9
EVAL_PYTHON=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/.venv-magazine-exp1/bin/python
ANN_DEPS="$PWD/DynamicEdgeGraph/stage1_candidate_pruning/.ann_deps"
export OMP_NUM_THREADS=32
export MKL_NUM_THREADS=32
export OPENBLAS_NUM_THREADS=32
ROOT=DynamicEdgeGraph/stage1_candidate_pruning/outputs/pdf_dataset_v3_potential_edges_20261206
GRAPH=$ROOT/graph
VIEWS=$ROOT/inputs/retrieval_views.jsonl
for ROUTE in qwen3_0_6b_dense gte_qwen2_1_5b_dense bge_en_icl_dense mxbai_dense gte_large_dense bm25; do
 if [ ! -s "$GRAPH/route_candidates/top20/$ROUTE.jsonl" ] || [ ! -s "$GRAPH/route_resources/$ROUTE.json" ]; then
  PYTHONPATH="$ANN_DEPS${PYTHONPATH:+:$PYTHONPATH}" "$ANN_PYTHON" -m DynamicEdgeGraph.stage1_candidate_pruning.src.vldocir_full_retrieval \
   --views "$VIEWS" --models-root "$ROOT/models" --output "$GRAPH" --route "$ROUTE" --batch-size 256 --ef-search 256
 fi
done
if [ ! -s "$GRAPH/route_candidates/structural.jsonl" ] || [ ! -s "$GRAPH/route_resources.json" ]; then
 PYTHONPATH="$ANN_DEPS${PYTHONPATH:+:$PYTHONPATH}" "$ANN_PYTHON" -m DynamicEdgeGraph.stage1_candidate_pruning.src.retrieve_candidates \
  --config DynamicEdgeGraph/stage1_candidate_pruning/configs/pdf_v3_structural_20261206.json
fi
"$EVAL_PYTHON" -m DynamicEdgeGraph.stage1_candidate_pruning.src.build_pdf_v3_route_graph \
 --run "$GRAPH" \
 --canonical DynamicEdgeGraph/datasets/pdf_dataset_v3_golden_qa_20261206/canonical_nodes.jsonl \
 --views "$VIEWS" \
 --qa DynamicEdgeGraph/datasets/pdf_dataset_v3_golden_qa_20261206/qa_gold_pdf_dataset_v3_modality_rebalanced_2600.jsonl \
 --node-vectors "$ROOT/models/qwen3_0_6b_dense/view_vectors.npy" \
 --query-vectors "$ROOT/query_models/qwen3_0_6b_dense/view_vectors.npy" --dense-k 48
