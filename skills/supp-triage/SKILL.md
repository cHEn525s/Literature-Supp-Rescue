---
name: supp-triage
description: >
  Stage 0 read-only standalone supplement triage for .bib/.xlsx/.csv/.tsv inputs with
  optional body PDF & PMC XML clue scanning (body-clue-v2), NCBI idconv/EPMC/EFetch XML
  enrichment, title-based DOI recovery, Crossref relation lookup, 4-tier likelihood
  classification (CONFIRMED/LIKELY/UNKNOWN/UNLIKELY), and LR-aligned bucketing (A1-A3/B1-B3).
  TRIGGER when: user has a batch of bibliographic records (.bib/.xlsx/.csv) or body PDFs
  and wants to estimate which papers have supplementary materials/protocols and build a
  batched acquisition ledger without modifying original inputs.
---

# Supp-Triage — 第 1 步：通用只读分诊与四档附件预判

## 技能导航卡
| 维度 | 说明 |
|---|---|
| **什么时候用我** | 刚拿到一批 `.bib` / `.xlsx` / `.csv` / `.tsv`（可附带正文 PDF 目录，如 `Literature-Rescue` 产出的 `正文 PDF/`），尚未开始批量抓附件（代理态）。 |
| **开箱即用脚本** | `scripts/supp_triage.py --input <文件或目录> [--pdf-dir <正文PDF目录>] --work-dir <独立工作目录>`（支持 `--offline` / `--skip-epmc` / `--skip-doi-recovery` / `--skip-relations` / `--recheck`）。 |
| **完成标志 → 下一步** | 产出 `_state/supp_master.json`、`_state/manifest.json` 与 `triage_summary.json` → **不切网，转交 `supp-execute` 跑 Stage A**。 |

## 核心流程与红线
1. **严格只读与通用去重**（`scripts/input_reader.py`）：绝不改写原始文件；动态按表头名匹配 `.xlsx/.csv/.tsv`（识别 LR 正文表时**不会**误把正文「已取得」当成附件已完成）；自动探测同目录 `正文 PDF/` 并支持 `--pdf-dir`；跨文件重复 DOI 折叠至 `canonical_uid`，统一主键 `uid`。
2. **4 项轻量存在性预判信号**（纯本地 / 公开 API，不碰校园网、不撞反爬）：
   - 本地正文 PDF 扫描（`scripts/body_clues.py`，规则 `body-clue-v2`，含通用词、医学顶刊增强词与 PDF 嵌入外链）；
   - NCBI `idconv` + Europe PMC `search`/`fullTextXML`（熔断自动回退 **NCBI EFetch XML**；无本地 PDF 时直接扫描 PMC 全文 XML 正文文本）；
   - 题录文献类型初筛（`Editorial / Letter / Comment / Erratum / News / Retraction / Meeting Abstract` 等）；
   - 纯无 DOI/PMID 题录走 `Crossref → EuropePMC → OpenAlex` 反查 DOI；其余未命中条目轻查 Crossref `relation`（`is-supplemented-by` / `has-part`）。
3. **四档预判分级（`supp_likelihood`）与分桶（对齐 LR `A1–A3 / B1–B3`）**：
   - `CONFIRMED`（XML/hasSuppl=Y/正文外链/Crossref 外链）｜`LIKELY`（正文 PDF 或 PMC XML 正文命中线索）｜`UNLIKELY`（完整正文扫描 0 命中且无外部命中，或非研究类型）｜`UNKNOWN`（无正文/扫描件且无外部命中；**严禁仅凭非 PMC `hasSuppl=N` 判 `UNLIKELY`**）。
   - `A1`：PMC / EPMC / S3 云桶；`A2`：开放出版商或开放仓储/Crossref 外链；`A3`：无 DOI/URL 残余；`B1`：Elsevier（`10.1016`，含内置公开 CDN 第二跳）；`B2`：校园/EasyConnect 多社轮转直连；`B3`：`ego-browser` 浏览器人机协同。
4. **低 Token 回报**：只汇报精简统计表（唯一篇数、正文匹配数、四档预判分布、各桶总计与默认活跃数、DOI 补回数），不打印逐条清单。
