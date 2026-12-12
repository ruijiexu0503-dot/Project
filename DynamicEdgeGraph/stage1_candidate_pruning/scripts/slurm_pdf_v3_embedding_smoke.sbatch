#!/bin/bash
#SBATCH --job-name=v3-graph-smoke
#SBATCH --account=hk-project-p0021977
#SBATCH --partition=dev-gpu-b200
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=96G
#SBATCH --time=01:00:00
#SBATCH --output=DynamicEdgeGraph/stage1_candidate_pruning/logs/pdf_v3_graph_smoke_%j.out
#SBATCH --error=DynamicEdgeGraph/stage1_candidate_pruning/logs/pdf_v3_graph_smoke_%j.err
set -euo pipefail
cd /hfs2/data/project/hk-project-p0025545/ka_dv3352/Project
module purge
module use /software/easybuild/aarch64/modules/all
module load Python/3.13.1-GCCcore-14.2.0 CUDA/13.0.2
EVAL_PYTHON="$PWD/DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python"
RUN=DynamicEdgeGraph/stage1_candidate_pruning/outputs/pdf_dataset_v3_potential_edges_20261206
SMOKE=$RUN/smoke
mkdir -p "$SMOKE"
if command -v nvidia-smi >/dev/null 2>&1; then nvidia-smi; fi

"$EVAL_PYTHON" - <<'PY'
import json
from pathlib import Path
out = Path("DynamicEdgeGraph/stage1_candidate_pruning/outputs/pdf_dataset_v3_potential_edges_20261206/smoke")
views = [json.loads(line) for line in (Path("DynamicEdgeGraph/stage1_candidate_pruning/outputs/pdf_dataset_v3_potential_edges_20261206/inputs/retrieval_views.jsonl")).open() if line.strip()][:128]
if len(views) != 128:
    raise ValueError("smoke input is smaller than the fixed 128-node fixture")
(out / "retrieval_views.jsonl").write_text(
    "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in views), encoding="utf-8")
PY

ROUTES=(qwen3_0_6b_dense gte_qwen2_1_5b_dense bge_en_icl_dense mxbai_dense gte_large_dense)
for ROUTE in "${ROUTES[@]}"; do
  "$EVAL_PYTHON" -m DynamicEdgeGraph.stage1_candidate_pruning.src.vldocir_freeze_embeddings \
    --views "$SMOKE/retrieval_views.jsonl" --output "$SMOKE/models" \
    --route "$ROUTE" --device cuda --batch-size 16
done

 "$EVAL_PYTHON" - "$SMOKE/models" <<'PY'
import json, sys
from pathlib import Path
models = Path(sys.argv[1])
expected = ["qwen3_0_6b_dense", "gte_qwen2_1_5b_dense", "bge_en_icl_dense", "mxbai_dense", "gte_large_dense"]
summaries = {}
for route in expected:
    directory = models / route
    summary = json.loads((directory / "embedding_summary.json").read_text())
    vectors = __import__("numpy").load(directory / "view_vectors.npy", mmap_mode="r")
    if summary["range"] != {"start": 0, "end": 128, "total_views": 128}:
        raise ValueError(f"smoke range mismatch for {route}: {summary['range']}")
    if vectors.shape[0] != 128 or not vectors.shape[1]:
        raise ValueError(f"smoke vectors invalid for {route}: {vectors.shape}")
    summaries[route] = {"shape": vectors.shape, "device": summary["embedding"]["device"]}
print(json.dumps({"smoke": "PASS", "routes": summaries}, sort_keys=True))
PY
