# τ-Knowledge

本项目使用 `tau2-bench` 提交 `fc0055dc4e0a316c3f83133267fbd6faaa770992` 的 `banking_knowledge` 域，固定 97 道银行任务与 698 篇知识文档。每题一个 `tasks/task_*.json`，共享检索语料来自 `documents/*.json`。银行状态和正式评分由上游运行时读取。[任务配置](../../baselines/tau-knowledge/skill-evolution/experiment.yaml) · [上游来源](https://github.com/sierra-research/tau2-bench/tree/fc0055dc4e0a316c3f83133267fbd6faaa770992)

- [upstream-manifest.json](upstream-manifest.json) 固定银行域文件及哈希。
- [upstream-checkout-manifest.json](upstream-checkout-manifest.json) 固定上游 checkout 文件及哈希。

本地上游 checkout 保留在旧实验目录的 `data/upstream/tau2-bench/`。需要准备初始环境时按交接文档获取固定提交并校验清单。[τ-Knowledge 交接](../../experiments/tau-knowledge/skill-evolution/runs/tau/HANDOFF.md)
