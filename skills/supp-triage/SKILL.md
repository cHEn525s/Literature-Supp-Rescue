---
name: supp-triage
description: >
  Stage 0 read-only Literature-Screen supplement triage: enhanced oncology RCT body PDF
  clue & annotation URI scanning (ls-body-clue-v2-oncology), NCBI idconv/EPMC metadata
  enrichment, and DAG bucketing (SA1/SA2/SB1/SB2/MANUAL_NO_DOI). TRIGGER when: user wants
  to audit a Literature-Screen project for missing supplementary materials/protocols or
  build a batched supplement acquisition plan without modifying LS files.
---

# Supp-Triage — 第 1 步：LS 只读分诊与肿瘤正文复扫

## 技能导航卡
| 维度 | 说明 |
|---|---|
| **什么时候用我** | 需要对 LS 项目（默认人工 `include` 队列）摸底哪些文献有补充材料线索、哪些可走 PMC/OA/Elsevier/校园网，尚未开始批量下载。 |
| **开箱即用脚本** | `scripts/supp_triage.py --ls-project <LS项目目录> --work-dir <独立工作目录> --scope include` |
| **完成标志 → 下一步** | 产出 `_state/supp_master.json` 与 `triage_summary.json` → **不切网，转交 `supp-execute` 跑 Stage A**。 |

## 核心流程
1. **严格只读**：通过 `scripts/ls_reader.py` 只读提取 LS `source_id`、DOI/PMID/PMCID、正文 PDF SHA-256 及文本缓存，绝不改写 LS 目录。
2. **肿瘤正文增强复扫**：`scripts/body_clues.py` 按冻结 `ls-body-clue-v2-oncology` 扫描页文本与 PDF 超链接注释 URI（计算 `<page>\t<sha256>\n` `text_digest`），定位 `page_text` 与 `pdf_uri:`。
3. **轻量元数据补全与分桶**：前置 NCBI `idconv` 补 PMCID（遇 EPMC 超时自动熔断），通过 `scripts/supp_ledger.py` 分入 `SA1_EPMC_ZIP`、`SA2_OPEN_DIRECT`、`SB1_ELSEVIER_API`、`SB2_CAMPUS_DIRECT`、`MANUAL_NO_DOI`。
