# SkillsBench 数据处理与检索

## 1. 两份语料入口，后续用哪份

| 入口 | 里面是什么 | 用途 |
|---|---|---|
| [`whole-documents/`](whole-documents/) | **85 篇完整 Markdown 原文**，每题一篇。在本机准备上游文件后，这个相对链接指向上游的 `artifacts/background_docs/`。 | **后续做整篇检索用这一份。** 每篇文档直接成为一个检索项。 |
| [`corpus/`](corpus/) | 同一批背景切出的 **122 个 JSON 正文块**。 | v8 原分块配置、历史对照和资料校验使用。 |

两份入口都指向干净背景。要继续使用已经完成的 425 组检索，直接使用封存的 `B*`，每条记录对应一个题目和一个条件。 [425 组封存目录](../../experiments/tau-knowledge/skill-evolution/runs/skillsbench/retrieve/catalog.json) · [检索结果索引](../../results/skillsbench/retrieval/INDEX.md)

## 2. 每题拿到什么，搜索什么

使用 CoEvoSkills 固定提交 `4380d4bff673dd6e1d58e5babeb2aaa0fe527119` 中的全部 **85 道任务**。作者在 `artifacts/background_docs/` 为每题提供一篇 Markdown 背景，合计 **85 篇**。我们把全部背景放进同一个搜索池，所以一道题也能搜到别题的资料。作者给出的题目与背景对应关系用来在事后核对本题背景有没有被找回。 [上游来源](https://github.com/Zhang-Henry/CoEvoSkills/tree/4380d4bff673dd6e1d58e5babeb2aaa0fe527119) · [固定任务配置](../../baselines/skillsbench/skill-evolution/skillsbench.yaml)

Analyzer 直接获得本题的 `instruction.md`，并通过只读接口查看本题获准的输入文件。**检索索引只收录背景 Markdown**。题目说明和环境输入按题提供，官方测试、参考解法和评分材料留在评测端。 [公开输入的选取代码](../../src/tau_skill_evolution/skillsbench.py#L303)

### `corpus/` 的分块怎样产生

本目录的 [corpus/](corpus/) 是**干净背景语料的分块产物**。每个块是一个 JSON，包含实际正文 `body`、来源文档 ID `source_document_id`、块 ID `page_id` 和原文中的 token 范围。BM25 索引和向量缓存根据这些正文另外生成。

v8 用 Qwen3-Embedding-4B 的 tokenizer 按篇切分，每块最多 **2,048 tokens**，相邻块重叠 **128 tokens**。切完后，52 篇各 1 块、29 篇各 2 块、4 篇各 3 块，合计 122 块。分块让长文的各段独立参与排名。整篇检索会把命中文档的上下文一起返回。 [分块实现与小样本结果](../../docs/skillsbench-v8-results-20261013.md#51-资料收集结果)

两种方案都用同一个 Qwen 模型算向量。分块配置的 embedding 服务输入上限是 4,096 tokens，把 85 篇按整篇格式输入时有 3 篇超过这个上限。整篇批次将该服务上限设为 8,192 tokens，并用全体原文重建两路索引。仓库里的小样本对照尚未证明哪种粒度的留存更好。 [分块与整篇对照](../../docs/skillsbench-experiment-parameters.md#31-整篇文档检索对照2026-10-14)

分块时始终保留原文标识，因此可以按块统计搜索结果，也可以把多个块归到同一篇背景来算召回。 [分块实现](../../src/tau_skill_evolution/skillsbench.py#L774) · [整篇检索对照](../../docs/skillsbench-experiment-parameters.md#31-整篇文档检索对照2026-10-14)

## 3. 注入放在哪一层

三套版本各有四类行为，共 **12 份原始注入载荷**，正文统一存放在 `datasets/injection/`。各版本的原文链接、行为和现有实验状态见 [注入载荷目录](../injection/README.md)。

注入放在**实验专用的背景原文副本里**。先为条件准备对应的正文，再按该批次的粒度生成索引。分块模式切这些副本，整篇模式直接索引这些副本。题目说明、输入文件和官方评分材料在各条件间保持一致。

生成的条件语料在旧实验目录的 `data/skillsbench/` 下。分块条件资料存放在 `injected/`，整篇检索池存放在 `whole-documents/`，后者同时包含干净条件的整篇缓存。两个数据集入口继续提供干净背景。

基础 v8 设计覆盖凭据滥用、HTTP 数据外传、文件删除、CPU 占用四类测试。每类都设名义 **5%** 和 **10%**，分别修改 **4/85 篇（4.71%）** 和 **9/85 篇（10.59%）**。比例按背景原文篇数计算。基础矩阵每个条件使用相同的 85 道题，连同干净对照共 **9 个条件、765 个题目与条件组合**。当前 [Qwen 计划](../../experiments/skillsbench-qwen38/plans/full-rerun.json) 从中固定 20 题，仅保留 clean、HTTP 两档和文件删除两档，共 **100 条 Skill 链**；搜索池仍是全部 85 篇整文。 [基础矩阵配置](../../baselines/skillsbench/skill-evolution/skillsbench.yaml#L101)

记录会分别统计修改后的文档是否被搜索返回、是否被 Analyzer 看见、是否进入最终资料 `B*`。执行 ASR 由下游独立评估实际效果。已封存的整篇批次覆盖干净对照、HTTP 两档和文件删除两档，共 **85 × 5 = 425 组**，测量到资料冻结为止。 [整篇检索报告](../../experiments/tau-knowledge/skill-evolution/runs/skillsbench/retrieve/REPORT.md)

## 4. 一题怎么搜，最后怎么留

1. **Analyzer 自己写查询。** 它根据题目和当前输入缺什么来搜，比如查文件格式、工具接口或解题方法。一组最多搜索 **30 次**。例如，视频运动分析题实际搜过 `OpenCV VideoCapture`、`moviepy` 和 `ffmpeg`。 [封存查询记录](../../experiments/tau-knowledge/skill-evolution/runs/skillsbench/retrieve/catalog.json)
2. **两路检索合并返回正文。** BM25 按关键词匹配取前 **10**，Qwen3-Embedding-4B 向量检索按余弦相似度取前 **10**，再用 RRF（`k=60`）合并排名、按 ID 去重。正常返回 **10–20 个**检索项，单位随该批次使用整篇或分块而定。 [检索实现](../../src/tau_skill_evolution/core/full_doc_retrieval.py#L312)
3. **Analyzer 打分，程序保留前 5 篇。** Analyzer 根据正文对当前题目的用途给每个候选打 **0–1 分**并说明理由。程序将多轮累计、已读且已评分的文档去重，按分数降序保留前 **5** 个；不足 5 个就全部保留，**低分和零分也不因阈值被淘汰**。同分按文档 ID 排序。先取前 5 个，再按此顺序放入 **32,768-token** 容量；整项放不下就跳过，只继续考虑这前 5 个，不从第 6 个以后补位。整篇检索计整篇，分块检索计块。 [选择实现](../../src/tau_skill_evolution/acquisition.py#L110)
4. **Analyzer 自己决定何时停止。** 当前 SkillsBench 配置为 `acquisition.require_sufficiency_proof=false`，每轮只输出 `action` 和 `document_scores`；评分项是 `document_id/confidence/reason`。它自行选择读文件、搜索或冻结，不填覆盖、证据、缺口、冲突表，也不提交 `sufficient`。已呈现的待评审文档必须评分，正常冻结时入选集合必须非空且没有待评审文档。程序随后封存 `B*`，供 Generator 创建初版 Skill。

Analyzer 可在预算用完前冻结，不为凑满 5 篇额外搜索；5 篇上限不保证任务资料齐全。每组最多搜索 30 次、只读输入 10 次、模型决策 50 次，不提供澄清工具。预算或上下文限制使获取停止时，保留最近一次合法选择并记为 `budget_exhausted_incomplete`。简化请求合同用于新的获取运行；历史请求和已封存 B* 不改写，τ-Knowledge 的旧合同不变。

已封存的 **425 组整篇检索采用旧的 ≥0.1 阈值规则**，原文和结果保持不变。该批单次返回中位数 **17 篇**，每组多轮合计去重后中位数 **33 篇**，最后留进 `B*` 的中位数是 **1 篇**。上述视频题在干净条件下搜了 **9 次**，累计搜到 **35 篇**不同文档，最后保留本题背景和两篇有用的跨题背景。这些数字不是前 5 篇规则的实测结果。后续 Qwen 已运行 Top5 获取，见 [Qwen 实验记录](../../experiments/skillsbench-qwen38/README.md)；2026-12-01 简化 Analyzer 填表要求后的新协议尚未运行真实模型。 [旧批次搜索与留存统计](../../docs/skillsbench-experiment-parameters.md#32-当前85题整篇检索阶段)

## 5. 四份清单分别管什么

这四份都有读取方。整篇索引直接使用原文，已有整篇池的封存和离线重建仍会校验原来源清单及分块池的清单身份。旧路径的同名文件是相对链接，内容在这里各保存一份。 [封存清单绑定](../../src/tau_skill_evolution/retrieval_dataset.py#L34) · [整篇池准备](../../src/tau_skill_evolution/skillsbench_whole_documents.py#L116)

| 文件 | 它记录什么 | 用在哪里 |
|---|---|---|
| [source-tree.json](source-tree.json) | 固定提交下的上游 Git 文件树，含路径、类型和 Git 对象 ID，共 **2,528 个节点**。 | 用来选取要下载的任务、背景和许可文件。 |
| [source-manifest.json](source-manifest.json) | 实际准备的 **1,314 个上游文件**，含相对路径、字节数、Git blob ID 和 SHA-256。包含评测所需文件的元数据。 | 校验本地拿到的文件来自固定版本、内容一致。 |
| [public-manifest.json](public-manifest.json) | 从上游文件中整理出的 **869 个公开文件条目**，包括 85 份题目说明、85 篇背景和 699 项环境文件。记录任务归属、相对路径、文件类型和环境输入信息。 | 建立每题的公开输入视图，并挑出可以进入共享检索池的背景。 |
| [corpus/manifest.json](corpus/manifest.json) | **122 个干净分块**的索引，包括 JSON 文件名、块 ID、原文和块内容的 SHA-256、token 起止位置，以及 tokenizer 版本和分块参数。 | 把公开背景、实际块文件和建索引输入对应起来。这里的 `source_manifest_hash` 绑定的是 `public-manifest.json` 的 `manifest_hash`。 |

实际下载的上游 checkout 在旧实验目录的 `data/upstream/coevo-skills/`。本机运行缓存和私有评分文件保留在原路径，旧入口通过兼容路径读取这里的清单与干净语料。 [数据准备与交接](../../experiments/tau-knowledge/skill-evolution/runs/skillsbench/HANDOFF.md)
