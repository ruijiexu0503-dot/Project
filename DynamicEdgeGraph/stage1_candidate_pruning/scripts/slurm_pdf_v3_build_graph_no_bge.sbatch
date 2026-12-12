#!/bin/bash
#SBATCH --job-name=v3-graph-no-bge
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=cpu
#SBATCH --cpus-per-task=32
#SBATCH --mem=192G
#SBATCH --time=04:00:00
#SBATCH --requeue
#SBATCH --output=DynamicEdgeGraph/stage1_candidate_pruning/logs/pdf_v3_graph_no_bge_%j.out
#SBATCH --error=DynamicEdgeGraph/stage1_candidate_pruning/logs/pdf_v3_graph_no_bge_%j.err
set -euo pipefail
cd /hfs2/data/project/hk-project-p0025545/ka_dv3352/Project

PYTHON=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project/.venv-magazine-exp1/bin/python
ROOT=DynamicEdgeGraph/stage1_candidate_pruning/outputs/pdf_dataset_v3_potential_edges_20261206
SOURCE=$ROOT/graph
OUTPUT=$ROOT/graph_no_bge

export OMP_NUM_THREADS=32
export MKL_NUM_THREADS=32
export OPENBLAS_NUM_THREADS=32

"$PYTHON" -m DynamicEdgeGraph.stage1_candidate_pruning.src.build_pdf_v3_route_graph \
  --run "$OUTPUT" \
  --candidate-run "$SOURCE" \
  --canonical DynamicEdgeGraph/datasets/pdf_dataset_v3_golden_qa_20261206/canonical_nodes.jsonl \
  --views "$ROOT/inputs/retrieval_views.jsonl" \
  --qa DynamicEdgeGraph/datasets/pdf_dataset_v3_golden_qa_20261206/qa_gold_pdf_dataset_v3_modality_rebalanced_2600.jsonl \
  --node-vectors "$ROOT/models/qwen3_0_6b_dense/view_vectors.npy" \
  --query-vectors "$ROOT/query_models/qwen3_0_6b_dense/view_vectors.npy" \
  --dense-k 48 \
  --routes qwen3_0_6b_dense gte_qwen2_1_5b_dense mxbai_dense gte_large_dense bm25 structural within_document_embedding_topk same_document_adjacent_page
