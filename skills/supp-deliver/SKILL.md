---
name: supp-deliver
description: >
  Stage C pure-offline LR-style 4-deliverable generator and 4-equation reconciler for
  Literature-Supp-Rescue (补充材料/{3-digit-num}-{DOI}/<filename>, 补充材料下载情况.xlsx,
  lossless residual pending .bib/.xlsx/.csv/.tsv, 下载日志.jsonl, final_reconciliation.csv).
  TRIGGER when: supplement acquisition finishes and user wants to export audited folder
  deliverables and run --verify-only 4-equation verification without touching original inputs.
---

# Supp-Deliver — 第 3 步：纯离线 4 件套交付与四等式验收

## 技能导航卡
| 维度 | 说明 |
|---|---|
| **什么时候用我** | Stage A 或 Stage B 告一段落，准备输出可直接阅读/续跑的每组 4 件套并验收对账（**纯本地离线，不挑网络与 Agent**）。 |
| **生成交付包并验收** | `scripts/supp_deliver.py --work-dir <工作目录> --out-dir <独立新交付目录>` |
| **仅独立复核** | `scripts/supp_deliver.py --verify-only <交付目录> --work-dir <工作目录>` |
| **完成标志** | 输出 `"all_pass": true`、`final_reconciliation.csv` 与每组 4 件套完整，且**原始输入目录 0 修改**。 |

## 每组输出 4 件套与四等式校验
1. **`补充材料/`**：按篇建子目录 `{3位序号}-{DOI非法字符换下划线}/<原文件名>`（无 DOI 用 `cite_key` 或 `uid`，重名自动编号，跨目录重复 DOI 按 `canonical_uid` 自动复用）；剔除正文 PDF（SHA-256 查重）、COI、Visual Abstract 与 `.xml` 壳，并校验 `.zip` 完整性。
2. **`补充材料下载情况.xlsx`**：含 `补充材料清单` 与 `抓取日志` 两个工作表；增量续跑时不覆盖历史「已取得 / 确认无附件」行；严格区分 `已取得`、`确认无附件`、`预判无附件(未抓)`、`线索不足(未抓)`、`待核查(unknown)`、`暂缓(deferred)` 与 `失败`。
3. **剩余待抓清单**（仅含未取得且未确认为无附件的条目，可直接喂回下一轮续跑）：原 `.bib` 按原始文本块无损过滤；原 `.xlsx/.csv/.tsv` 按原表头导出，文件名追加 `-{本轮完成}-{剩余待抓}`。
4. **`下载日志.jsonl`**：按组拆分尝试记录，补齐 `number`、`rel_dir` 与 `rescued_sha256`。
5. **四等式硬核验**：① `本轮已取得 + 本轮确认无附件 + 剩余待抓 == 本轮活跃输入数`；② `补充材料/` 实盘文件数、非空与 ZIP 完整性和 Excel `附件数量` 精确一致（零 `.xml` 壳）；③ 剩余待抓清单条目数 == `剩余待抓` 且与已完成零重叠；④ `历史已完成 + 本轮已取得 + 本轮确认无附件 + 剩余待抓 == 本组输入总数`。
