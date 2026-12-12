# Stage 1: Multi-route candidate pruning

This is a read-only, candidate-generation experiment. It never changes
EvidenceNet nodes or embeddings and never treats a query evidence label as a
Node--Node edge label. Retrieval is bounded: dense search uses FAISS HNSW ANN,
BM25 uses an inverted index, and structural construction is outside the
semantic-candidate Stage 1 union.

Every pipeline entry point first runs the additive Type-aware Retrieval View
Eligibility Audit. It has no global minimum-token gate: it preserves the
1,204-node frozen-view baseline, reuses Formula views, creates separate views
for eligible short text/formula/identifier Nodes, and records visual or policy
excluded Nodes for review. It never overwrites existing views or embeddings.
The additive views are an audited input for a future explicitly configured
coverage-expansion route; they are not silently merged into baseline metrics.

## Run

```bash
python -m DynamicEdgeGraph.stage1_candidate_pruning.src.type_aware_eligibility \
  --config DynamicEdgeGraph/stage1_candidate_pruning/configs/smoke.yaml
python -m DynamicEdgeGraph.stage1_candidate_pruning.src.audit_inputs \
  --config DynamicEdgeGraph/stage1_candidate_pruning/configs/smoke.yaml
python -m DynamicEdgeGraph.stage1_candidate_pruning.src.retrieve_candidates \
  --config DynamicEdgeGraph/stage1_candidate_pruning/configs/smoke.yaml
python -m DynamicEdgeGraph.stage1_candidate_pruning.src.sweep_thresholds \
  --config DynamicEdgeGraph/stage1_candidate_pruning/configs/smoke.yaml
python -m DynamicEdgeGraph.stage1_candidate_pruning.src.evaluate \
  --config DynamicEdgeGraph/stage1_candidate_pruning/configs/smoke.yaml
```

Use `pilot.yaml` on a GPU Slurm job after auditing paths and resource
availability. `slurm_stage1.sbatch` is deliberately account/partition neutral.
The checked-in configs target the gated
`anonymous-8421/VL-DocIR-RepresentativeSubset` repository and download only
its `questions.jsonl` and `question_evidences.jsonl` files through the
authenticated Hugging Face environment. They do not target the full VL-DocIR
question corpus. Absent or incompatible inputs are reported rather than
silently substituted.

Outputs are versioned under `outputs/<run_id>/`. Thresholds are route-specific.
Without independently verified Node-pair labels, metrics are explicitly
reported as unavailable rather than fabricated.

## PDF Dataset V3: frozen-node RouteGraph

The 2026-12-06 V3 path is additive and does not rerun parsing or Canonical Node
Generation. `prepare_pdf_v3_graph_inputs.py` materializes one retrieval view per
Canonical Node. Candidate discovery uses the full node database, never the
Golden QA target subset. The V3 candidate routes are Qwen3-Embedding-0.6B,
GTE-Qwen2-1.5B-instruct, BGE-en-ICL, mxbai-embed-large-v1,
gte-large-en-v1.5, SQLite FTS5 BM25, and the existing document/page-window
structural route. The existing `RouteGraph._local_edges` routes also contribute
document-local embedding Top-3 and adjacent-page Top-2 proposals. Dense and
BM25 graph input is Top-20 per source; structural edges use the configured
two-page window.

The B200 nodes use ARM64 Grace CPUs, so the embedding jobs use HoreKa's
ARM64 Python 3.13 module and a separate `.venv-b200` runtime
(PyTorch 2.11/CUDA 13.0 and Transformers 4.57.6); the x86-64 login-node
environment is not executable there. Bootstrap this environment with
`scripts/slurm_pdf_v3_b200_runtime.sbatch` before submitting the B200 smoke or
embedding array. The array writes validated 5,000- or 10,000-view shards and
merges each encoder only after complete contiguous coverage. Completed shards
are reused only when their model configuration and retrieval-view hash match.
The graph job resumes completed routes from their resource manifests and
atomically writes `route_graph_directed.jsonl`,
`potential_edges_undirected.jsonl`, and `graph_evaluation_report.json` under
`outputs/pdf_dataset_v3_potential_edges_20261206/graph/`.

The B200 smoke job runs all five encoders on a fixed 128-node view sample
without reading Golden QA. The existing software smoke tests separately cover
the dense/lexical/structural route union and RouteGraph construction. Formal
embedding and graph jobs are submitted with `afterok` dependencies. Candidate
discovery reads only Canonical Node retrieval views and frozen node embeddings;
it never consumes QA-derived queries, target IDs, answer claims, answers, or
topics. The graph builder writes both graph files before opening the QA file.
It then evaluates QA with separately frozen Qwen query vectors and counts
states with the existing
`train_gold_frozen_ranker.make_samples` candidate-generation logic. No Edge
Encoder, network, attention, or loss training is launched.
