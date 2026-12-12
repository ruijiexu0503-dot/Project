#!/usr/bin/env bash
#SBATCH --job-name=v3-residual-B
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=16
#SBATCH --mem=160G
#SBATCH --time=01:00:00
#SBATCH --output=DynamicEdgeGraph/dynamic_retrieval/logs/%x-%j.out
#SBATCH --error=DynamicEdgeGraph/dynamic_retrieval/logs/%x-%j.err

set -euo pipefail
project=/hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
cd "${project}"
module purge
module use /software/easybuild/aarch64/modules/all
module load Python/3.13.1-GCCcore-14.2.0 CUDA/13.0.2
python_bin="${PYTHON_BIN:-${project}/DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python}"
split=DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2
stage1=DynamicEdgeGraph/stage1_candidate_pruning/outputs/pdf_dataset_v3_potential_edges_20261206
output="${OUTPUT:?set OUTPUT to a fresh run directory}"
epochs="${EPOCHS:-1}"
export PYTHONUNBUFFERED=1 TOKENIZERS_PARALLELISM=false
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader

"${python_bin}" DynamicEdgeGraph/dynamic_retrieval/src/train_pdf_v3_residual_ranker.py \
  --data "${split}" \
  --canonical DynamicEdgeGraph/datasets/pdf_dataset_v3_golden_qa_20261206/canonical_nodes.jsonl \
  --retrieval-views "${stage1}/inputs/retrieval_views.jsonl" \
  --query-views "${stage1}/inputs/query_views.jsonl" \
  --node-vectors "${stage1}/models/qwen3_0_6b_dense/view_vectors.npy" \
  --query-vectors "${stage1}/query_models/qwen3_0_6b_dense/view_vectors.npy" \
  --graph "${stage1}/graph_no_bge/route_graph_directed.jsonl" \
  --preferences "${split}/retrieval_outcome_preferences_combined_v1/retrieval_outcome_preferences.jsonl" \
  --output "${output}" --epochs "${epochs}" --seed 20261208 --device cuda
