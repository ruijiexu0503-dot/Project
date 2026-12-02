# Dynamic Retrieval

`DynamicEdgeRanker` computes directed edge vectors from frozen node representations, then updates them using the query and the selected evidence. The network shares its parameters across documents. The design and original network checks are in `NETWORK_BUILD_REPORT.md`.

The build-stage network is `network_v2_build_20261117`. It uses shared query/content projection, a separately masked context projection, and a 12-dimensional feature vector per route. Directed routes are pooled per target before scoring. The network supports empty evidence states, dense-only candidates, optional A/E heads, context and edge ablations, and versioned checkpoints. The synthetic configuration is `configs/network_synthetic.json`.

## Gold200 training

Run from the repository root with PyTorch, Transformers and a local Qwen3 embedding model. The checked-in Gold200 split uses canonical text views from both Snapshots C and D. The two snapshots together contain all 290 distinct Gold node IDs across the training and test files. Their documents also supply the other nodes that can be retrieved.

```bash
DATA=DynamicEdgeGraph/dynamic_retrieval/runs/gold200_frozen_ranker_v1_20261119
python DynamicEdgeGraph/dynamic_retrieval/src/train_gold_frozen_ranker.py \
  --data "$DATA" --model EvidenceNet/models/Qwen3-Embedding-0.6B \
  --out "$DATA/state_ranker_audit" --audit-only
```

`--audit-only` uses the real candidate policy and reports how much of the available supervision can be used before fitting. For a fit, omit `--audit-only` and choose a fresh output directory. Set `--nodes` once per replacement canonical JSONL. Pass `--edges` to use an existing directed graph. The default builds directed links to up to three semantic neighbours and two adjacent-page nodes per source within each document. Dense retrieval also proposes candidates, including across documents. The scorer sees only routes from selected sources that have an actual link to the proposed target. This selected-set trainer supplies no traversal-depth trace, so it encodes depth as unknown (−1) in both training and rollout. The text view uses up to 512 tokens of canonical content, including text associated with image or table nodes.

A training label describes the information a target adds to the current selected set. The trainer uses `answer_claims[*].supporting_evidence_indices` for audited claim coverage and `reviewed_states.jsonl` in the split directory when present. `--reviews` selects a different review file. Each review identifies a training `draft_id`, the `selected_ids`, a `candidate_id`, a `gain` (0 no additional support, 1 partial support, 2 complete support), and its `rationale`. Jointly supported claims count as covered only when all their required nodes are present. Unjudged candidates remain eligible for retrieval and are masked from the training loss. The previous auxiliary gain classifier is disabled. A missing candidate or a state with insufficient judgements reduces available supervision. Check the audit before interpreting a training run.

For two automatically labelled partial candidates, the trainer can also rank by the number of distinct outstanding claims each would complete. Each annotated claim has equal weight in this training signal. The loss excludes reviewed partial candidates from this count when their exact claim coverage is unspecified. A query contributes one optimizer step with equal weight across its usable states. The audit reports gain-grade comparisons, partial-claim comparisons, reachable preference reversals and states with a legal incoming edge to a judged candidate. Training history records steps with nonzero gradients at the first linear layer of the dynamic edge update.

The 12 model-reviewed judgements shipped with Gold200 cover two training queries. Other queries can contribute a claim-count preference when enough annotated candidates are reachable. Legacy Gold200 pilot checkpoints used different meanings for the same 12 feature slots. Use a checkpoint trained with the matching feature policy; new checkpoints identify it as `directed_provenance_v1` under `metadata.supervision.feature_policy`.

During retrieval evaluation, the ranker chooses its first and subsequent nodes. Gold is used for scoring its output. The older `runs/p0_vldocir_mini_20261115` contains a separate page-level dataset with its own node IDs and labels.

On HoreKa, the launchers expect the repository's `EvidenceNet/.venv_qwen` environment and local encoder weights. Submit from the repository root.

```bash
mkdir -p DynamicEdgeGraph/dynamic_retrieval/logs
sbatch DynamicEdgeGraph/dynamic_retrieval/scripts_train_gold200_frozen_ranker.sbatch
```

## Tests

```bash
python -m unittest discover -s DynamicEdgeGraph/dynamic_retrieval/tests -p 'test_*.py' -v
```
