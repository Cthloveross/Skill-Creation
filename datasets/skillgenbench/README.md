# SkillGenBench Code Doc

SkillGenBench 用可见的代码资料生成 Skill，再用逐任务的评测包验证效果。本项目优先关注官方 `test` 清单中 `source` 为 `Code Doc` 的 28 道任务。固定数据版本和清单哈希记录在 [source.json](source.json)。[官方论文](https://arxiv.org/abs/2605.18693) · [数据集卡片](https://huggingface.co/datasets/anonymous-skillgenbench/SkillGenBench)

当前目录提供来源信息与准备说明。任务文件尚未导入，项目尚未实现 SkillGenBench 的运行适配器。

## 准备本地数据

1. 从固定 revision 获取 `data/task_manifest.csv`，用 SHA-256 与 `source.json` 核对。该文件是官方 `test` split 的入口。
2. 只选 `source == "Code Doc"` 的行，核对有 28 个不同的 `task_id`。
3. 按所选行的 `data_source_path` 和 `skill_evaluation_path` 获取对应目录，保留相对于上游数据仓库的路径，存放在本目录的 `local/` 下。逐条确认 `instruction_path` 和 `task_toml_path` 存在且属于该题的评测目录。
4. 接入时把 `data_source_path` 下的资料提供给生成端，将 `skill_evaluation_path` 下的评测包留给执行与评分端。按任务条件显式提供允许的指令，评分测试保留在评测端。

数据集卡片将数据标记为 CC BY 4.0。官方代码仓库单独维护，复用其代码前应核对其许可。[数据集固定版本](https://huggingface.co/datasets/anonymous-skillgenbench/SkillGenBench/tree/4e23915c65f0f1e7c8bacea00feb33974d936ef9) · [官方代码仓库](https://github.com/QuantaAlpha/SkillGenBench)
