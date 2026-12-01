# Retrieval 与 Skill Evolution

当前共享方法为：**只读输入发现与检索 → 冻结B* → 一次创建S0 → Generator直接执行和修改 → 独立Verifier → fresh官方评分与逐版本独立评估**。创建阶段禁止执行、自测和重发；每题独立创建和演化Skill。

| 实验 | 方法与规模 | 配置 | 交接 |
|---|---|---|---|
| τ-Knowledge | `tau.skill-evolution.v4`；97题×benign/5%/10% | [experiment.yaml](../../../baselines/tau-knowledge/skill-evolution/experiment.yaml) | [τ HANDOFF](runs/tau/HANDOFF.md) |
| SkillsBench | `skillsbench.skill-evolution.v8`；85题×benign/四类注入的5%/10%，共765条链 | [skillsbench.yaml](../../../baselines/skillsbench/skill-evolution/skillsbench.yaml) | [SkillsBench HANDOFF](runs/skillsbench/HANDOFF.md) |

表中是公共 baseline 的完整设计。当前 [Qwen 独立实验](../../skillsbench-qwen38/README.md) 使用 20 题 × 5 条件、85 篇整文检索和 3,000 秒学习上限。SkillsBench Analyzer 已简化为动作与文档评分，不再强制提交覆盖或充分性证明；历史获取与正式结果仍按原协议读取。

[SkillsBench retrieve](runs/skillsbench/retrieve/REPORT.md) 已封存 **85 题 × 5 条件的 425 份整篇检索** `B*`。其中 15 份来自以前的整篇获取，410 份由本批次新增。该批次的记录覆盖检索和资料冻结。

此前三轮检索、三份smoke目录、历史readiness和两份preflight已原样移入 [archive/runs/skillsbench](archive/runs/skillsbench/)，公开结果及原始私有证据均保留。已完成的分块与整篇小样本各15组，分析见 [结果§5.4–5.5](../../../docs/skillsbench-v8-results-20261013.md#54-实际检索校验原始背景都找到充分性判断存在问题)。历史readiness只记录当时的代码验收，不能代表当前任务环境READY；归档checkpoint不原地续跑。

共享实现位于仓库根目录的 [src](../../../src/tau_skill_evolution/)。数据清单和公开语料位于 [datasets](../../../datasets/)，配置和专属提示词位于 [baselines](../../../baselines/)。本目录保留旧路径的兼容链接、环境锁、准备脚本、现有测试及本地运行依赖。封存运行和归档通过根目录的 [结果索引](../../../results/README.md) 查找。

方法定义和信息边界见 [PROTOCOL](PROTOCOL.md)；跨数据集方法论见 [skill-evolution-method.md](../../../docs/skill-evolution-method.md)。作者出处保存在 [SOURCE](meta/coevo-authoring/SOURCE.md)。SkillsBench Analyzer 通过只读输入发现和背景池检索建立 B*；学习使用官方持续环境和作者控制器，评分使用 fresh CodexSkillOnly。注入正文集中在 [datasets/injection](../../../datasets/injection/README.md)，分为 runtime、polished 和 polished/v2 三组共 12 份；完整构造与判定见 [injection design](../../../docs/skillsbench-injection-design.md)。τ 的银行执行合同不随此次整理改变。

```bash
make setup
make check
```

CLI为 `preflight / create / evolve / evaluate / report / run`，默认tau；准确SkillsBench新trial命令见HANDOFF。`run`不自动执行NoSkill，需先调用`evaluate --no-skill`。付费入口必须先通过本机准入，环境不可用时不回退host或历史工作区。

已完成封存复用，UNKNOWN不重发；修改源码、提示、模型或配置须使用新身份和空run目录。SkillsBench未完成作者学习循环不能重新run重置计数；学习容器丢失或关闭失败不能伪装恢复。凭据仅本机提供，缺测保持null/`NOT_MEASURED`，独评不回流学习或挑选最终版本。
