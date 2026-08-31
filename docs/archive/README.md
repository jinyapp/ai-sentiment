# docs/archive —— 已归档/退役文件

本目录收纳已被新实现取代、仅留档备查的文件，**不参与任何运行路径**。

| 文件 | 原位置 | 状态 / 去向 |
|---|---|---|
| `config_overview.txt` `crawl_time_rules.txt` `execution_instructions.txt` | 仓库根目录 | Excel 配置方案（xlsx）的文本导出，已由 `docs/方案-舆情监测简报系统.md`、`docs/项目配置状态确认.md`、`docs/运维笔记.md` 取代 |
| `keyword_library.json` | `data/`（位于 gitignore 内） | 未接线的设计稿：其匹配引擎 `pipeline/keywords.py` 与变体挖掘 `pipeline/expand_variants.py` 从未实现、从未被引用；运行时词库唯一真源见下 |
| `太原舆情系统爬取配置方案*.xlsx`（2 个） | `knowledge/` | 词库**设计源**（Excel 版），运行时不再直接读取；如需用 Excel 编辑词库，改后需重新导出 txt 真源 |

> **运行时词库真源**：`config/word_libs/` 下 5 个 txt（属地兜底 / 负面预警场景 / 负面信号 / 热点主题 / 内容分类标签），由 `pipeline/keyword_utils.py` 解析，严禁删除或改名。
