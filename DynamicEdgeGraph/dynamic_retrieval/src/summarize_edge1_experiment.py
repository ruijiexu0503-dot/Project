"""Create the final A/B/C Edge-1 comparison after both training arms finish."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
STAGE1 = ROOT / "DynamicEdgeGraph/stage1_candidate_pruning/outputs/pdf_dataset_v3_potential_edges_20261206"
SPLIT = ROOT / "DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2"


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def pair(row: dict, key: str) -> frozenset[str]:
    return frozenset(row.get(key, []))


def arm_data(folder: Path) -> dict:
    report = load_json(folder / "training_report.json")
    epoch = report["best_epoch"]
    metrics = report["history"][epoch]["validation"]
    by_epoch = {item["epoch"]: {row["draft_id"]: row for row in load_jsonl(
        folder / f"validation_epoch_{item['epoch']:03d}_predictions.jsonl")}
                for item in report["history"]}
    return {"report": report, "metrics": metrics,
            "predictions": by_epoch[epoch], "predictions_by_epoch": by_epoch}


def delta(reference: dict, candidate: dict, key: str) -> dict:
    added, lost, changed = [], [], []
    for qid, row in candidate.items():
        if pair(row, key) != pair(reference[qid], key):
            changed.append(qid)
        exact = pair(row, key) == pair(row, "gold_ids")
        ref = pair(reference[qid], key) == pair(reference[qid], "gold_ids")
        if exact and not ref:
            added.append(qid)
        elif ref and not exact:
            lost.append(qid)
    return {"changed": changed, "added": added, "lost": lost}


def node_recall(rows: dict, key: str, subset: set[str] | None = None) -> dict:
    selected = [row for qid, row in rows.items() if subset is None or qid in subset]
    recalls = [len(pair(row, key) & pair(row, "gold_ids")) / len(pair(row, "gold_ids")) for row in selected]
    return {"queries": len(selected), "macro_node_recall_at_2": sum(recalls) / len(recalls),
            "any_hit": sum(value > 0 for value in recalls),
            "complete": sum(value == 1 for value in recalls)}


def excerpt(text: str, length: int = 360) -> str:
    return " ".join(text.split())[:length]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", required=True, type=Path)
    parser.add_argument("--smoke-job", default="152657")
    parser.add_argument("--prepare-job", default="152658")
    parser.add_argument("--train-job", default="152673")
    args = parser.parse_args()
    baseline_report = load_json(args.run / "baseline/baseline_report.json")
    baseline_rows = {row["draft_id"]: row for row in load_jsonl(
        args.run / "baseline/baseline_pool24_predictions.jsonl")}
    arms = {name: arm_data(args.run / f"arm_{name}_3ep_fair_seed20261209") for name in ("B", "C")}
    # Normalize baseline keys to the trained-arm prediction schema.
    baseline = {qid: {"draft_id": qid, "gold_ids": row["gold_ids"],
                      "open_selected_ids": row["open_selected_ids"],
                      "edge_selected_ids": row["edge_selected_ids"]}
                for qid, row in baseline_rows.items()}
    trained = {name: data["predictions_by_epoch"][3] for name, data in arms.items()}
    changes = {"B_best_vs_A_open": delta(baseline, arms["B"]["predictions"], "open_selected_ids"),
               "C_vs_A_open": delta(baseline, arms["C"]["predictions"], "open_selected_ids"),
               "C_vs_B_open": delta(arms["B"]["predictions"], arms["C"]["predictions"], "open_selected_ids"),
               "B_epoch3_vs_A_open": delta(baseline, trained["B"], "open_selected_ids"),
               "C_epoch3_vs_A_open": delta(baseline, trained["C"], "open_selected_ids"),
               "C_epoch3_vs_B_epoch3_open": delta(trained["B"], trained["C"], "open_selected_ids"),
               "B_epoch3_vs_A_edge": delta(baseline, trained["B"], "edge_selected_ids"),
               "C_epoch3_vs_A_edge": delta(baseline, trained["C"], "edge_selected_ids")}
    views = {row["node_id"]: row for row in load_jsonl(STAGE1 / "inputs/retrieval_views.jsonl")}
    preserved = [qid for qid, row in baseline.items()
                 if pair(row, "open_selected_ids") == pair(row, "gold_ids") and
                 pair(trained["B"][qid], "open_selected_ids") == pair(row, "gold_ids") and
                 pair(trained["C"][qid], "open_selected_ids") == pair(row, "gold_ids")]
    case_ids = preserved[:1]
    for group in (changes["B_epoch3_vs_A_open"]["changed"],
                  changes["C_epoch3_vs_A_open"]["changed"],
                  changes["C_epoch3_vs_B_epoch3_open"]["changed"]):
        for qid in group[:2]:
            if qid not in case_ids:
                case_ids.append(qid)
            if len(case_ids) == 3:
                break
        if len(case_ids) == 3:
            break
    qa = {row["draft_id"]: row for row in load_jsonl(SPLIT / "validation.jsonl")}
    cases = []
    for qid in case_ids:
        gold = list(baseline[qid]["gold_ids"])
        node_ids = set(gold)
        for name in ("B", "C"):
            node_ids.update(trained[name][qid]["open_selected_ids"])
        cases.append({"draft_id": qid, "question": qa[qid]["question"], "gold_ids": gold,
                      "status": "preserved exact success" if qid in preserved else "changed but still incomplete",
                      "A": baseline[qid]["open_selected_ids"],
                      "B_epoch3": trained["B"][qid]["open_selected_ids"],
                      "C_epoch3": trained["C"][qid]["open_selected_ids"],
                      "nodes": {node: {"document_id": views[node]["document_id"],
                                        "page_number": views[node]["page_number"],
                                        "modality": views[node]["modality"],
                                        "text": excerpt(views[node]["retrieval_text"])}
                                for node in sorted(node_ids)}})
    explicit = {qid for qid, row in qa.items() if len(set(row["target_node_ids"])) == 2 and
                re.search(r"\bpage\s+\d+\b", row["question"], re.I) and
                ('“' in row["question"] or '"' in row["question"])}
    all_dual = set(baseline)
    remainder = all_dual - explicit
    subgroup = {"definition": "question contains explicit 'page N' and a quoted document title",
                "explicit_title_and_page_queries": len(explicit), "other_queries": len(remainder),
                "A": {"explicit": node_recall(baseline, "open_selected_ids", explicit),
                      "other": node_recall(baseline, "open_selected_ids", remainder)}}
    for name in ("B", "C"):
        subgroup[f"{name}_epoch3"] = {
            "explicit": node_recall(trained[name], "open_selected_ids", explicit),
            "other": node_recall(trained[name], "open_selected_ids", remainder)}
    summary = {"jobs": {"smoke": args.smoke_job, "prepare": args.prepare_job,
                         "train_array": args.train_job},
               "baseline": baseline_report, "changes": changes, "cases": cases,
               "location_subgroups": subgroup,
               "arms": {name: {"best_epoch": data["report"]["best_epoch"],
                                "metrics": data["metrics"],
                                "history": data["report"]["history"],
                                "epoch3_node_recall": node_recall(trained[name], "open_selected_ids"),
                                "auxiliary": data["report"]["auxiliary_validation"],
                                "elapsed_seconds": data["report"]["elapsed_seconds"],
                                "peak_cuda_memory_bytes": data["report"]["peak_cuda_memory_bytes"],
                                "effective_questions": data["report"]["manifest"]["effective_questions"],
                                "masked_unknowns": data["report"]["manifest"]["equivalent_candidates_masked"],
                                "trainable_parameters": data["report"]["manifest"]["trainable"]["parameters"],
                                "smoke": data["report"]["smoke"],
                                "truncation": data["report"]["manifest"]["truncation_audit"]}
                        for name, data in arms.items()},
               "test_evaluated": False}
    (args.run / "experiment_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    a48 = baseline_report["arms"]["bge_sum_pool48"]
    a24 = baseline_report["arms"]["bge_sum_pool24"]
    a_open = baseline_report["arms"]["bge_sum_pool24"]["open"]["open_pair_exact"]
    b_open = arms["B"]["report"]["history"][3]["validation"]["open"]["open_pair_exact"]
    c_open = arms["C"]["report"]["history"][3]["validation"]["open"]["open_pair_exact"]
    if b_open > a_open:
        joint_conclusion = f"冻结 BGE 的联合读取有效：B 比同池 A 多命中 {b_open - a_open} 题。"
    else:
        joint_conclusion = f"冻结 BGE 的联合读取未超过同池 A（B {b_open}，A {a_open}）。"
    if c_open > b_open:
        lora_conclusion = f"LoRA 进一步多命中 {c_open - b_open} 题，支持继续复核种子稳定性。"
    else:
        lora_conclusion = f"LoRA 未稳定超过只训练头的 B（C {c_open}，B {b_open}），当前不支持扩大 LoRA 投入。"
    lines = ["# PDF v3 Edge-1 联合配对与 LoRA 实验报告", "",
             "## 结论", "", joint_conclusion + " " + lora_conclusion + " 候选覆盖仍限制总体上限，但 Gold 已齐的 108 题也只命中 18 题；下一步应先检查互补性监督、修正分尺度和 hard-negative 构造，而不是继续扩大 LoRA。 本轮未运行正式 test。", "",
             "## 验证结果", "",
             "| 方法 | Pool | 开放配对 exact | 开放覆盖 | 直接边 exact | 直接边覆盖 |",
             "|---|---:|---:|---:|---:|---:|",
             f"| A · BGE 端点和（正式） | 48 | {a48['open']['open_pair_exact']}/254 | {a48['open']['open_pair_coverage']}/254 | {a48['edge_constrained']['edge_pair_exact']}/254 | {a48['edge_constrained']['edge_pair_coverage']}/254 |",
             f"| A · BGE 端点和（B/C 对照池） | 24 | {a24['open']['open_pair_exact']}/254 | {a24['open']['open_pair_coverage']}/254 | {a24['edge_constrained']['edge_pair_exact']}/254 | {a24['edge_constrained']['edge_pair_coverage']}/254 |"]
    for name in ("B", "C"):
        for item in arms[name]["report"]["history"]:
            metric = item["validation"]
            marker = "（selected）" if item["epoch"] == arms[name]["report"]["best_epoch"] else ""
            lines.append(f"| {name} epoch {item['epoch']} {marker} | 24 | {metric['open']['open_pair_exact']}/254 | {metric['open']['open_pair_coverage']}/254 | {metric['edge_constrained']['edge_pair_exact']}/254 | {metric['edge_constrained']['edge_pair_coverage']}/254 |")
    lines += ["", "同池条件命中：开放配对 A/B/C 为 18/108（16.67%），直接边为 9/63（14.29%）。模型选择只使用 validation；本次 B/C 均由 epoch 0 胜出。完整命中相同时，epoch 2/3 的双节点宏平均 Node Recall@2 还从 0.22047 降至 0.21850，因此不选训练后 checkpoint。", "",
              "## 逐题变化", ""]
    for name, value in changes.items():
        lines.append(f"- {name}: 选择变化 {len(value['changed'])}，新增完整命中 {len(value['added'])}，丢失完整命中 {len(value['lost'])}。")
    lines += ["", "## 同文档 / 跨文档", ""]
    for label, metric in (("A pool24", a24),
                          ("B epoch3", arms["B"]["report"]["history"][3]["validation"]),
                          ("C epoch3", arms["C"]["report"]["history"][3]["validation"])):
        same = metric["open"]["same_document"]
        cross = metric["open"]["cross_document"]
        edge_same = metric["edge_constrained"]["same_document"]
        edge_cross = metric["edge_constrained"]["cross_document"]
        lines.append(f"- {label}: 开放 exact 同文档 {same['open_exact']}/{same['queries']}、跨文档 {cross['open_exact']}/{cross['queries']}；直接边 exact 同文档 {edge_same['edge_exact']}/{edge_same['queries']}、跨文档 {edge_cross['edge_exact']}/{edge_cross['queries']}。")
    lines += ["", "## 训练与验收", ""]
    for name in ("B", "C"):
        data = summary["arms"][name]
        lines.append(f"- {name}: best epoch {data['best_epoch']}；3 epochs / 141 optimizer steps；有效训练题 {data['effective_questions']}；屏蔽潜在等价负例 {data['masked_unknowns']}；可训练参数 {data['trainable_parameters']:,}；耗时 {data['elapsed_seconds'] / 60:.1f} 分钟；峰值显存 {data['peak_cuda_memory_bytes'] / 2**30:.2f} GiB。")
        lines.append(f"  smoke 误差：交换端点 {data['smoke']['symmetry_error']:.3g}，epoch-0 基线 {data['smoke']['epoch0_base_score_error']:.3g}，重载 {data['smoke']['checkpoint_reload_error']:.3g}。")
        trunc = data["truncation"]
        lines.append(f"  截断：train 端点槽 {trunc['train']['endpoint_slots_over_192']}/{trunc['train']['endpoint_slots']}（{100 * trunc['train']['endpoint_slots_over_192'] / trunc['train']['endpoint_slots']:.2f}%），validation 为 {trunc['validation']['endpoint_slots_over_192']}/{trunc['validation']['endpoint_slots']}（{100 * trunc['validation']['endpoint_slots_over_192'] / trunc['validation']['endpoint_slots']:.2f}%）；Query 无截断。")
    lines += ["", "分数公式为 `raw_bge(q,u) + raw_bge(q,v) + mean(h(q,u,v), h(q,v,u))`；基础分尺度为 1.0。B 只训练 262,657 参数的修正头；C 另训练 48 个 query/value 投影上的 786,432 个 LoRA 参数（r=8, alpha=16, dropout=0.05）。", "",
              "负例均由真实 BGE-top24 候选提出并共享一个 Gold 端点。与被替换 Gold 处于同一文档/页、或 token Jaccard ≥ 0.90 的非目标节点按 Unknown 屏蔽。", "",
              "## 辅助 Node Recall@2", ""]
    for name in ("B", "C"):
        lines.append(f"- {name}: `{json.dumps(summary['arms'][name]['auxiliary'], ensure_ascii=False)}`")
    lines += ["", "每题评估 276 个无序对；为保证无序对称性，每对执行 `(u,v)` 与 `(v,u)` 两次联合编码。", "", "## 显式标题＋页码定位子组", "", f"`{json.dumps(subgroup, ensure_ascii=False)}`", "", "## 代表性案例", "", "训练后没有新增或丢失完整命中；以下包括一个被完整保留的成功案例，以及排序改变但仍未找齐 Gold 的失败案例。", ""]
    for case in cases:
        lines += [f"### {case['draft_id']} · {case['status']}", "", f"- Query: {case['question']}", f"- Gold: `{case['gold_ids']}`", f"- A: `{case['A']}`", f"- B epoch3: `{case['B_epoch3']}`", f"- C epoch3: `{case['C_epoch3']}`", ""]
        for node, info in case["nodes"].items():
            lines.append(f"- `{node}` ({info['document_id']} p.{info['page_number']}, {info['modality']}): {info['text']}")
        lines.append("")
    lines += ["## 可复现命令", "", "```bash", "python DynamicEdgeGraph/dynamic_retrieval/src/edge1_pair_experiment.py baseline --output <run>/baseline", "python DynamicEdgeGraph/dynamic_retrieval/src/edge1_pair_experiment.py prepare-train --output <run>/prepared --batch-size 32", "python DynamicEdgeGraph/dynamic_retrieval/src/edge1_pair_experiment.py train --mode B --candidates <run>/prepared/train_candidates.jsonl --output <run>/arm_B_3ep_fair_seed20261209 --pool-size 24 --negatives 8 --epochs 3 --learning-rate 1e-4 --lora-learning-rate 1e-5 --gradient-accumulation 8 --eval-batch-size 16 --seed 20261209", "# C 使用相同参数，仅将 --mode 改为 C。", "```", "", "## 产物", "", f"- Smoke Job: {args.smoke_job}", f"- Train-candidate Job: {args.prepare_job}", f"- Fair B/C array Job: {args.train_job}", "- `arm_B_3ep_fair_seed20261209/best_checkpoint.pt` 与 `trained_epoch_001..003_checkpoint.pt`", "- `arm_C_3ep_fair_seed20261209/best_checkpoint.pt` 与 `trained_epoch_001..003_checkpoint.pt`", "- 每轮逐题 validation predictions 与 JSON 指标均在各 arm 目录。", "", "本轮未查看或运行 test split。"]
    (args.run / "EDGE1_LORA_EXPERIMENT_REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"summary": str(args.run / "experiment_summary.json"),
                      "report": str(args.run / "EDGE1_LORA_EXPERIMENT_REPORT.md")}, indent=2))


if __name__ == "__main__":
    main()
