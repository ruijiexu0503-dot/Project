# Edge-1 下一轮任务书｜v2 难负例轮换与显式边特征

**请用冻结的 Qwen3-Embedding-4B 做两组配对实验。** 两组逐题、逐轮使用完全相同的负例。先判断 v2 负例库能否帮助纯文本模型在 276 个候选对中选对第一名，再判断加入文档、页距和模态特征能否带来额外收益。每题输出两个不同节点，不按 query 类型分流。

本轮数据范围为 train 和 validation。以下命令供已有 GPU 配额内执行，任务不包含提交 `sbatch`。首轮工作量为两臂各 3 个 epoch，后续种子和更大模型由本轮结果决定。

## 1. 对照怎么设

| 角色 | 每题每轮的负例 | 边特征 | 用途 |
|---|---|---|---|
| BGE 基线 | 无训练 | 无 | 开放完整命中 18/254，已有边 Top-1 命中 9/254 |
| 历史对照，直接复用 | 同一题三轮固定使用 8 个混合负例，列表损失 | 关闭 | 开放命中在 epoch 0–3 为 18、17、17、16，已有边为 9、8、9、7 |
| **A · 纯文本** | v2 库每题 32 对，每轮分层抽 8 对，列表损失 | `none` | 与历史对照同轮比较，估计筛查、负例构成和跨轮轮换的整体效果 |
| **B · 文本＋结构** | 与 A 使用相同的样本、顺序和损失 | `structural` | 与 A 同轮、同题比较，估计增加结构分支的效果 |

上轮两种列表损失模型在第 3 轮选对了完全相同的 16 题。相对 BGE，均新增 4 题、丢失 6 题。A 优于历史对照可以支持继续用 v2，具体收益可能来自筛查、选例或轮换。B 对 A 的增量衡量结构分支的贡献。[历史混合负例＋列表损失报告](runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_qwen4b_supervision_v1/B_mixed_listwise_seed20261210/training_report.json) · [历史逐题预测](runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_qwen4b_supervision_v1/B_mixed_listwise_seed20261210/validation_epoch_003_predictions.jsonl)

## 2. 固定输入与训练设置

- 使用文档隔离的原 split、缓存的 RRF48 和 BGE top24。训练只用两个标注节点都在池内的 **369 题**。v2 每题含 8 个保留左端、8 个保留右端、16 个双端都错的候选负例。[训练候选](runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_lora_20261209_v1/prepared/train_candidates.jsonl) · [v2 数据与质检](runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_hard_negative_bank_v2/QUALITY_AUDIT.md)
- 两臂均用训练器的 **`--mode B`**，表示冻结预训练 4B、训练打分头。上述 A/B 是实验臂名称。使用同一种子初始化共享文本头，每题对 1 个正确对和 8 个负例做一次列表交叉熵。两臂共用训练及抽样种子 `20261210`，已生成的负例库构建种子为 `20261211`。
- 沿用原 tokenizer、双序平均打分、query 96 tokens、每端点 192 tokens、AdamW、学习率 `1e-4`、梯度累积 8 和验证 batch 16。每臂每轮应有 47 次参数更新，3 轮共 141 次。
- B 臂在文本打分上叠加零初始化的结构修正，由问题和两端文本的联合表示给同文档、同页、截顶于 32 页的页距、无序模态组合等特征赋权。两臂在 epoch 0 应逐题复现同一 BGE 首选。已有边作为独立输出口径评测，聚类仅用于构建训练负例。[训练入口](src/edge1_pair_experiment.py) · [结构特征定义](src/edge1_pair_features.py)

## 3. 执行命令与配对验收

从仓库根目录在原 B200 环境运行。命令先校验 v2 库哈希，再将两臂写入各自的新目录。重复执行时应另取运行目录，以免覆盖现有结果。

```bash
set -euo pipefail
export TRANSFORMERS_OFFLINE=1 HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
export OPENBLAS_NUM_THREADS=4 OMP_NUM_THREADS=4
pkg=DynamicEdgeGraph/dynamic_retrieval
split_dir="$pkg/runs/pdf_v3_no_bge_document_split_seed20261206_v2"
bank="$split_dir/edge1_hard_negative_bank_v2/train_negative_bank.jsonl"
candidates="$split_dir/edge1_lora_20261209_v1/prepared/train_candidates.jsonl"
run="$split_dir/edge1_bankv2_structure_v1"
py=DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python
printf '%s  %s\n' 2598f126360d9ee882e8d86138fb74650e976ef48bbb02accd6c2a84cb5c19a6 "$bank" | sha256sum --check
mkdir "$run"

for features in none structural; do
  "$py" -u "$pkg/src/edge1_pair_experiment.py" train \
    --mode B --joint-model-path EvidenceNet/models/Qwen3-Embedding-4B \
    --candidates "$candidates" --output "$run/${features}_seed20261210" \
    --negative-policy bank --negative-bank "$bank" --negatives 8 \
    --edge-features "$features" --loss-type listwise --pool-size 24 \
    --epochs 3 --learning-rate 1e-4 --gradient-accumulation 8 \
    --eval-batch-size 16 --seed 20261210 \
    2>&1 | tee "$run/${features}_seed20261210.log"
done

for epoch in 001 002 003; do
  draw="train_negative_draw_epoch_${epoch}.jsonl"
  cmp "$run/none_seed20261210/$draw" "$run/structural_seed20261210/$draw"
  sha256sum "$run/none_seed20261210/$draw"
done
```

每臂每轮应有 369 条抽样记录，每条 8 对。下表来自当前训练器的 CPU 预演。若两臂抽样文件不同，先核对题目、负例 ID、顺序、seed 和输入哈希，修复后再解释 B−A 的差值。[分层轮换实现](src/edge1_negative_bank.py)

| Epoch | 截至该轮用过的不同「题目、负例」组合 | 当轮抽样 JSONL 的 SHA-256 前 12 位 |
|---:|---:|---|
| 1 | 2,952 | `43bb8edbf220` |
| 2 | 5,703 | `001bb56a6704` |
| 3 | 8,287 | `581b8d245191` |

## 4. 怎样判断结果

**主指标是开放双节点完整命中。** 在全部 254 道双证据验证题上，每题从同一 top24 枚举 276 个无序对。保留 epoch 0–3 的完整结果，并预先固定每臂按开放完整命中选 checkpoint，同分取较早轮次，允许选 epoch 0。

| 要报告的指标 | BGE 参照 | 解释 |
|---|---:|---|
| 开放完整命中 / 条件开放完整命中 | 18/254、18/108 | 前者决定主任务收益。后者用同一分子，只在两个标注节点均已召回的题上解释排序效果 |
| 已有边 Top-1 / 条件已有边命中 | 9/254、9/63 | 先筛选图中至少一个方向存在直接边的对，再取最高分。在同一 checkpoint 上报告 |
| 节点 Recall@2 / 至少命中一个节点 | 22.05%、94/254 | 检查完整命中的变化是否伴随大量部分命中丢失 |

在同一张表上给出各 epoch 的 A、B 和历史对照。对 B−A、A−历史对照、各臂−BGE 分别列新增、丢失、净变化及题 ID。第 3 轮做固定轮次比较，另列各臂按规则选出的 checkpoint，避免 epoch 0 掩盖训练后的变化。

**专项检查只回答“哪里变好了”。**

1. 上轮共同丢失的 6 题前缀均为 `pdf_v3_modality_gold_20261206::`，尾号为 `0052、0357、0418、1156、1161、1167`。逐题列 A/B 首选、正确对名次及其与最高分错误对的分差。在 `0052、0357、0418、1167` 四题上，正确对与此前选错的对均跨文档且模态组合相同，结构特征完全一致。其余两题的文档关系不同。记录纠正一题的同时有无在其他题上新增失误。
2. 在 108 道正确对可选的验证题中，从保存的全池分数取出**保留一个正确端点、且结构特征向量与正确对相同**的错误对。逐题取这类错误对的最高分，统计正确对严格胜出的题数，平分单列。已从历史验证文件核出 **74 题、486 个竞争者**。BGE 胜出 **32/74**，历史固定混合 8＋列表损失第 3 轮胜出 **24/74**，均无平分。对 A/B 沿用同一批比较可直接衡量模型区分具体事实的能力。v2 训练库中的 123 题、598 个此类负例用于训练侧分析。

## 5. 决策与交付

- **A 或 B 的最佳训练轮严格超过 18/254**，用预定第二个训练种子 `20261211` 复核。若主张结构有效，第二种子也应成对比较 A/B 并核对其抽样一致。B 高于 A 但仍低于或持平 BGE 时，记录相对收益，保留 BGE 为主基线。
- **两臂均未过线，且只改善平均名次**，先审核最高分错误对是否覆盖了另一条必要事实，以此决定如何修改监督。有监督效果跨种子复现后，再单独测每轮 16 个负例或 LoRA。
- 若只有已有边命中超过 9/254，将其列为已有边任务的发现。报告中给出新增与丢失，保留开放主指标的原选模规则。

在新运行目录交付一份中文结果报告、两臂 manifest、抽样哈希、逐轮预测与逐对分数、选中 checkpoint 路径和运行日志。报告首页说明 v2 轮换是否优于历史固定 8 个、显式结构是否优于同采样的纯文本臂，以及哪一项值得用下一种子复核。
