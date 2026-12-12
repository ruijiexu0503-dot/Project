# Edge-1 下一轮实验方案

**请先在冻结的 Qwen3-Embedding-4B 上只改变损失函数，检验同一组候选里正确证据对能否更常排第一。** 随后用一份固定的混合难例做交叉对照，区分损失和采样各自的作用。所有问题共用一个打分器，每题只输出两个不同节点。需要一条已有边时，取合法边中得分最高的一条。

## 1. 为什么先做这个实验

上一轮用训练规则选出的 8 个难负例重新打分。LoRA 第 3 轮让训练集上正确对排第一的题数从 25/369 升到 69/369。验证集上，正确对击败单个竞争者的比例也从 31.8% 升到 41.0%，但击败全部 8 个竞争者的题数从 18/108 降到 14/108。仅用这 8 个竞争者，就逐题复现了全池新增的 4 个完整命中和丢失的 8 个。第一项实验要回答的是，**把每个问题当成一次九选一，能否把平均排序上的收益转化为第一名的收益？** [上轮诊断](runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_qwen4b_20261210_v1/diagnosis/EDGE1_QWEN4B_DIAGNOSIS.md) · [逐题验证分数](runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_qwen4b_20261210_v1/diagnosis/validation_probe_scores.jsonl)

## 2. 实验矩阵与执行顺序

| 顺序 | 模型 | 每题 8 个负例 | 训练损失 | 回答的问题 |
|---|---|---|---|---|
| 对照，复用历史结果 | 冻结 4B＋可训练 head | 原始单端替换 | 平均 pairwise softplus | 原方案在相同预算下表现如何 |
| **① 首先运行** | 同上 | **与历史对照逐题相同** | **九选一交叉熵** | 只改损失有无收益 |
| ② | 同上 | 固定混合难例 | 平均 pairwise softplus | 只改采样有无收益 |
| ③ | 同上 | **与②逐题相同** | 九选一交叉熵 | 两项结合是否更好 |

对照臂的开放配对命中数在 epoch 0–3 分别为 **18、17、15、15**。比较各项改动时，同时列同一 epoch 的差值和按统一规则选出的 checkpoint。①与对照、③与②衡量损失效果。②与对照、③与①衡量采样效果。每臂都从同一预训练权重和同种子的初始 head 开始。[历史 B 臂报告](runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_qwen4b_20261210_v1/arm_B_3ep_seed20261210/training_report.json)

### 损失作用在哪个分数上

沿用现有总分 `s(q,u,v) = BGE(q,u) + BGE(q,v) + mean(h(q,u,v), h(q,v,u))`。每题的 9 个原始分数排成一行，第 0 项是标注正确对，下列两式任选实验指定的一式。集合交叉熵的温度固定为 1，各题独立归一化。训练时沿用原有梯度累积，每个问题的 loss 只除一次累积步数。

```python
# scores 形状为 [9]，由现有 model.score 生成
pairwise_loss = F.softplus(scores[1:] - scores[0]).mean()
listwise_loss = F.cross_entropy(scores.unsqueeze(0), scores.new_zeros(1, dtype=torch.long))
```

用小样本确认提高正确对的分数会降低交叉熵，交换负例顺序不影响结果。训练一步后检查 head 的梯度，在评估模式下用非零修正分复核节点交换和权重重载的一致性。实现入口已有打分、训练、候选枚举和 checkpoint 逻辑。[训练入口](src/edge1_pair_experiment.py) · [已有测试](tests/test_edge1_pair_experiment.py)

### 混合难例如何生成

仅用训练 split，在双端齐全的 369 题上生成一份清单供②③共用。将两个标注节点按 ID 排为 `a,b`。从 BGE top24 枚举无序对，各组按两个端点的 BGE logit 之和降序，用规范化节点对 ID 破同分。

| 配额 | 构造 | 可能等价的候选如何处理 |
|---|---|---|
| 2 对 | 保留 `a`，替换 `b` | 替换节点与 `b` 同文档同页，或词集合 Jaccard ≥ 0.90 时跳过 |
| 2 对 | 保留 `b`，替换 `a` | 对被替换的 `a` 应用同一规则 |
| 4 对 | 两个端点均不在标注集合 | 对每个端点分别与 `a,b` 比较，任一比较触发上述规则就跳过该对 |

先过滤、去重，再在各组从高分向下取足配额。已用现有训练缓存核过，**369/369 题都能凑齐 2＋2＋4**。三组的合格候选数在所有题中最少分别为 17、18、91。若实现出现不足，核对候选排序、页号字段、去重和掩码，记录具体题 ID。固定清单应有 2,952 个负例，记录每对的两个 ID、类别、基础分和清单哈希。另抽看高分候选是否也支持相同事实，列出歧义实例供解释。原始单端替换臂直接调用旧函数选出 8 个负例。[训练候选缓存](runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_lora_20261209_v1/prepared/train_candidates.jsonl)

## 3. 固定设置与启动入口

| 项目 | 本轮设置 |
|---|---|
| 数据与候选 | 沿用文档隔离的原 split、RRF48、缓存 BGE logits 及 BGE top24。训练只用两个标注节点均在池内的 369 题。验证固定为全部 254 道双节点题。 |
| 模型与输入 | B 臂冻结预训练 Qwen3-Embedding-4B，训练原有 655,873 参数 head，零初始化修正输出层。沿用正式 B200 环境、双序平均、原池化、query 96 tokens、每端点 192 tokens。 |
| 训练与推理 | 第一个种子 `20261210`，3 个 epoch，梯度累积 8，每个 epoch 47 次更新，共 141 次。AdamW、head LR `1e-4`、weight decay `0.01`、梯度裁剪 1.0、验证 batch 16。 |
| 输出位置 | 在同一 split 下新建 `edge1_qwen4b_supervision_v1/`，按损失、采样、模式和种子分目录。现有训练报告及权重用作只读对照。 |

给现有 `train` 子命令补充 `--loss-type {pairwise,listwise}` 和 `--negative-policy {shared,mixed}` 两个参数，默认取 `pairwise` 和 `shared`，保留旧调用。以下是**完成这两个参数的实现并通过 smoke 后**，在仓库根目录、沿用原 B200 Slurm 环境启动实验①的命令。旧 sbatch 配置了 B/C 数组，首轮只提交 B。[原 Slurm 配置](run_edge1_qwen4b_train.sbatch)

```bash
split_dir=DynamicEdgeGraph/dynamic_retrieval/runs/pdf_v3_no_bge_document_split_seed20261206_v2
DynamicEdgeGraph/stage1_candidate_pruning/.venv-b200/bin/python -u \
  DynamicEdgeGraph/dynamic_retrieval/src/edge1_pair_experiment.py train \
  --mode B --joint-model-path EvidenceNet/models/Qwen3-Embedding-4B \
  --candidates "$split_dir/edge1_lora_20261209_v1/prepared/train_candidates.jsonl" \
  --output "$split_dir/edge1_qwen4b_supervision_v1/B_shared_listwise_seed20261210" \
  --loss-type listwise --negative-policy shared \
  --pool-size 24 --negatives 8 --epochs 3 --learning-rate 1e-4 \
  --gradient-accumulation 8 --eval-batch-size 16 --seed 20261210
```

## 4. 评测、选择与交付

**正式评测每题给全部 276 个无序对打分。** 标注只在构建训练偏好和计算指标时使用。epoch 0 应复现下表的同池结果，同时逐题核对首选。出现差异时先追查候选顺序、分数和并列规则。[正式基线和实验报告](runs/pdf_v3_no_bge_document_split_seed20261206_v2/edge1_qwen4b_20261210_v1/EDGE1_QWEN4B_EXPERIMENT_REPORT.md)

| 口径 | 输出与分母 | BGE / epoch 0 |
|---|---|---:|
| 开放双节点完整命中，主指标 | 276 对中第一名恰好等于标注集合，全部 254 题 | **18/254** |
| 条件开放命中 | 同一分子，只在双端均已召回的 108 题统计 | 18/108 |
| 已有边 Top-1 | 先筛选图中至少一个方向存在直接边的对，再选第一名，全部 254 题 | **9/254** |
| 条件已有边命中 | 同一已有边分子，只在标注边可选的 63 题统计 | 9/63 |

1. **每个 epoch** 保存每个候选对的基础分与修正分，逐题记录首选节点对、合法边首选、正确对名次、最高分错误对以及两者分差。正确对缺席时名次和分差记为空。报告 Node Recall@2、相对 BGE 新增和丢失的题数及 ID。在 108 道双端齐全题上，从已保存的分数取出同一组原始 8 负例，复算各臂的逐对胜率和逐题第一名，便于与上轮诊断对应。
2. **先定选模规则**。每臂按开放完整命中数从 epoch 0–3 选 best，同分取较早 epoch。条件开放命中与主指标共用分子，不能提供第二个选模依据。已有边作为独立指标始终列出，若开放指标进步而已有边退步，只报告开放任务的收益。
3. **决定是否上 LoRA**。首个种子的最佳训练臂严格超过 18/254，才用预定种子 `20261211`、`20261212` 复核同一配置。新臂平分时按①、②、③的顺序选较早者复核。若两个复核种子也超过基线，再在相同种子、负例、损失和预算下比较 B 与 C。C 沿用上轮的 LoRA 设置，36 层 `q_proj/v_proj`、rank 8、alpha 16、dropout 0.05、LoRA LR `1e-5`。单个种子多命中一题只算复核信号。若各臂均未过线，交付最高分错误对的案例和结论，检查监督、歧义标注及区分两个节点所需的信息。本轮使用 train 和 validation，待监督方案稳定后再评估 8B/9B 的投入。
4. **交付一份可以核对的报告**。给出运行命令、配置、种子、负例清单及哈希、逐 epoch 指标、checkpoint 与逐题分数位置、Slurm 状态和资源消耗。至少解释一个新增和一个丢失完整命中的案例，指出具体换掉了哪个节点、替代证据缺少什么。若该类计数为零，直接写零。报告首页说明只改损失是否有效、加入双错难例是否有额外收益，以及证据是否支持继续 LoRA。
