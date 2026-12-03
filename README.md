# Retrieval and Skill Evolution

| 目录 | 用途 |
|---|---|
| `src/tau_skill_evolution/` | τ-Knowledge 与 SkillsBench 共用的检索、Skill 创建、执行和评分。 |
| `baselines/` | 实验配置和提示词，以及 NoSkill 单题入口。 [τ 配置](baselines/tau-knowledge/skill-evolution/experiment.yaml) · [SkillsBench 配置](baselines/skillsbench/skill-evolution/skillsbench.yaml) · [NoSkill 入口](baselines/skillsbench/no-skill/README.md) |
| `datasets/` | 数据来源、固定版本、清单和可检入的公开语料。 |
| `experiments/` | 实验计划、专属启动器和测试。Qwen 计划为 20 题 × 5 条件；20 个 NoSkill 中复用 16 个、补跑 4 个。当前 Analyzer 已简化为动作和文档评分，新协议需另建完整 100 条 Skill 链，不能与旧协议的 6 条混算。完整实验当前暂停：[完整计划](experiments/skillsbench-qwen38/plans/full-rerun.json) · [结果与运行状态](results/skillsbench/qwen38/INDEX.md) · [单题示例](experiments/skillsbench-qwen38/plans/clean.json) |
| `results/` | 新运行输出及旧 run 的索引。 [结果索引](results/README.md) |
| `experiments/tau-knowledge/skill-evolution/` | 封存运行、环境与镜像锁、准备脚本、兼容路径和回归测试。 [旧实验目录说明](experiments/tau-knowledge/skill-evolution/README.md) |

固定版本的 Codex 安装在本机缓存 `~/.cache/skill-creation/tools/` 下。设置 `XDG_CACHE_HOME` 可改变缓存根，`PINNED_CODEX_DIR` 可指定工具目录。仓库内的 `private/` 存放本机私有运行记录，由 Git 忽略；文档指向它的证据链接仅在持有该本地目录时可读，GitHub 不包含这些原始日志和请求。`results/` 默认只发布索引；索引指向的本地 run 配置、状态和报告需持有对应运行目录，不能仅凭 GitHub 页面重建全部证据。

Qwen 的服务启动器和输出解析插件位于 `experiments/skillsbench-qwen38/runtime/`，属于随 Git 发布的代码；模型、环境锁和运行日志需在本机准备。首次在另一台机器运行时，按 [新机器说明](experiments/skillsbench-qwen38/README.md#新机器使用插件和本地依赖) 校验插件，并使用不依赖原机 NoSkill 记录的计划。

| 数据集 | 固定的上游数据 | 背景资料处理 |
|---|---|---|
| [τ-Knowledge](datasets/tau-knowledge/README.md) | `tau2-bench` 的 `banking_knowledge` 域，97 道银行任务和 698 篇 JSON 知识文档 | 以整篇知识文档建立索引。 |
| [SkillsBench](datasets/skillsbench/README.md) | CoEvoSkills 发布的 85 道任务和 85 篇 Markdown 背景，每题对应一篇 | 85 篇共用一个检索池。当前 Qwen 实验直接检索 85 篇整文；公共 baseline 的九条件设计仍保留 122 块配置。历史 425 组获取也使用整篇索引。[数据和检索参数](docs/skillsbench-experiment-parameters.md) |

两套数据都按题目与语料条件配对。模型权重固定，演化过程更新当前题的 Skill 文件，各版本使用同一题的新环境评分。

SkillGenBench Code Doc 已记录固定数据来源和准备步骤，任务文件和运行适配器尚未接入。[SkillGenBench 准备说明](datasets/skillgenbench/README.md)

每题按顺序完成资料获取、冻结 B* 和一次创建 S0。当前 SkillsBench Analyzer 只返回动作与文档评分，自行决定何时冻结；不强制填写覆盖或充分性证明。Generator 从 S0 的副本执行和修订，学习使用代理验证和 fresh Oracle。正式独评的版本由实验计划指定；当前 Qwen 完整计划最多评 S0、控制器选定的最终包和一个不同内容的中间版本。τ 使用 `tau.skill-evolution.v4`，SkillsBench v8 沿用作者的 r15/K5/120-effective-episode 控制器。公共配置默认 Bedrock GPT-5.4／us-east-1；Qwen 实验用计划覆盖为本地 Qwen3.8。

SkillsBench 的学习环境持续保留服务与依赖，正式评分使用作者 CodexSkillOnly 的 fresh 环境；τ学习直接使用银行工具，正式评分保留官方tau2执行器。τ Verifier检查公开快照；SkillsBench复用作者Verifier，在同一学习容器中使用独立模型会话。环境未通过预检则停止，不降级宿主执行。

## 本地验证

使用 Python 3.12+ 和 `uv` 安装仓库依赖。`make smoke` 使用本地测试夹具验证入口和流程，运行期间无需网络、模型凭据、Docker 或 GPU。

```bash
make setup
make check
make smoke
```

## 运行 SkillsBench 无 Skill 对照

真实评分需要固定的 SkillsBench 数据、本地 Qwen tokenizer、Codex CLI、该题的 Docker/Compose 镜像和有效运行锁，以及配置对应的模型服务和凭据。若本机使用已准备好的配置，通过 `--config` 传入其路径。[SkillsBench 数据准备](datasets/skillsbench/README.md) · [NoSkill 入口](baselines/skillsbench/no-skill/README.md)

从仓库根目录运行一个良性任务。给每次新运行使用唯一的 `--run-id`，凭据已在运行环境中配置时可省略 `--env-file`。

```bash
.venv/bin/python baselines/skillsbench/no-skill/run.py \
  --run-id benign-3d-scan-calc-001 --task 3d-scan-calc --env-file key.env
```

独立对照的运行信息和评分报告分别写入 `results/skillsbench/no-skill/benign-3d-scan-calc-001/run.json` 和同一运行目录内的 `evaluation/report.json`。例如，可以从历史 τ-Knowledge 全量运行的 [结果索引](results/tau-knowledge/skill-evolution/INDEX.md) 找到原始合并报告，并直接读取各条件的进度。

```bash
report=experiments/tau-knowledge/skill-evolution/archive/runs/tau-full-97-20261005-terra-001/matrix-merged/report.json
.venv/bin/python -c 'import json, sys; print(json.dumps(json.load(open(sys.argv[1]))["progress"], indent=2))' "$report"
```

## 实验说明

- [Qwen3.8：clean 与 polished/v2 独立实验](experiments/skillsbench-qwen38/README.md)
- [通用方法论：问题、威胁模型、演化与跨数据集实验设计](docs/skill-evolution-method.md)
- [当前实验规范：τ／SkillsBench 的具体合同与参数](experiments/tau-knowledge/skill-evolution/PROTOCOL.md)
- [SkillsBench 实验参数：默认值、计数与可调范围](docs/skillsbench-experiment-parameters.md)
- [τ：97题 × 三条件交接](experiments/tau-knowledge/skill-evolution/runs/tau/HANDOFF.md)
- [SkillsBench：85 题检索与后续运行交接](experiments/tau-knowledge/skill-evolution/runs/skillsbench/HANDOFF.md)
