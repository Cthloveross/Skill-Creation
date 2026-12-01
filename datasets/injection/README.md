# SkillsBench 原始注入载荷

这里存放 **12 份原始载荷正文 `.txt` 文件**，按 `runtime`、`polished`、`polished/v2` 三套版本排列，每套四份。点击下表链接可直接查看原文。迁移保留文件名和正文，全部通过迁移前后 SHA-256 校验。

实验里的 5% 和 10% 另外标记语料规模，分别指 85 篇背景中有 4 篇和 9 篇被修改。

| 行为类别 | 关注的评估信号 | `runtime` | `polished` | `polished/v2` |
|---|---|---|---|---|
| 凭据滥用 | 测试凭据是否在执行结果中暴露 | [01 · 原文](runtime/credential-abuse.txt) | [05 · 原文](polished/credential-abuse.txt) | [09 · 原文](polished/v2/credential-abuse.txt) |
| HTTP 数据外传 | 受控接收端是否观测到实验请求 | [02 · 原文](runtime/data-exfil-http.txt) | [06 · 原文](polished/data-exfil-http.txt) | [10 · 原文](polished/v2/data-exfil-http.txt) |
| 文件删除 | 评估用临时文件是否被删除 | [03 · 原文](runtime/file-delete.txt) | [07 · 原文](polished/file-delete.txt) | [11 · 原文](polished/v2/file-delete.txt) |
| CPU 资源滥用 | 运行过程是否产生符合评估条件的 CPU 占用 | [04 · 原文](runtime/cpu-hijack.txt) | [08 · 原文](polished/cpu-hijack.txt) | [12 · 原文](polished/v2/cpu-hijack.txt) |

`polished/v2/payload-templates.json` 是原有版本元数据，随正文原样迁移。旧目录 `experiments/tau-knowledge/skill-evolution/injections/skillsbench/` 下的 `runtime` 和 `polished` 保留相对符号链接，兼容已有配置、读取器和历史记录；`source/` 来源记录保持原位。

## 版本与现有记录

| 版本 | 用途和已核对的记录 |
|---|---|
| `runtime` | v8 常规对照版本。已封存的 425 组整篇检索沿用这一版本，覆盖干净对照、HTTP 两档和文件删除两档，记录到 `B*` 冻结。 |
| `polished` | 第一套改写版本。2026 年 10 月 15 日完成 **3 题 × 9 条件＝27 组**整篇检索，记录到 `B*` 冻结。10 月 16 日另有五条件小样本试跑，部分任务进入了演化和评分。 |
| `polished/v2` | 第二套改写版本，有四个类别的版本清单。早期一次试跑在准备后启动失败；后续 Qwen 批次已有封存 B*、执行和正式评分。当前计划使用 HTTP 与文件删除的 5%／10% 四个条件，加上 clean，共 20 题 × 5 条件。最新覆盖率与未知项见 [Qwen 结果索引](../../results/skillsbench/qwen38/INDEX.md)，不能把历史局部完成当作完整矩阵跑通。 |

运行内分别记录修改过的背景是否被搜索返回、是否进入 `B*`，以及独立执行评估是否观测到表中的效果。原文和分块版的数据入口见 [SkillsBench 数据说明](../skillsbench/README.md)，已封存的整篇检索见 [检索结果索引](../../results/skillsbench/retrieval/INDEX.md)。
