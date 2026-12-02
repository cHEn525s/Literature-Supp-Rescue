---
name: supp-deliver
description: >
  Stage C pure-offline packager and 4-equation validator for frozen
  `literature-screen.supplement-handoff.v1` delivery packages (manifest.json, 逐条结果.jsonl,
  objects/<sha256>, evidence/<sha256>). TRIGGER when: supplement acquisition finishes and user
  wants to build or verify a handoff-v1 folder for Literature-Screen preview/import.
---

# Supp-Deliver — 第 3 步：纯离线打包 `handoff-v1` 与四等式自检

## 技能导航卡
| 维度 | 说明 |
|---|---|
| **什么时候用我** | Stage A 或 Stage B 告一段落，准备生成符合冻结 `literature-screen.supplement-handoff.v1` 契约的交接目录，供 Literature-Screen「补充材料中心 → 导入外部交接包」预览与确认导入。 |
| **打包并自检** | `scripts/supp_deliver.py --work-dir <工作目录> --mode ready_only --schema <handoff-v1.schema.json>` |
| **仅校验现有包** | `scripts/supp_deliver.py --verify-only <交接包目录> --schema <handoff-v1.schema.json>` |

## 自动契约审计与四等式校验
1. **自动契约升级与降级**：将 PMC S3 单文件下载规整为逐引用 `epmc_xml` 探针；无独立 `epmc_metadata` 的 `epmc_xml miss` 或无显式无附件声明/空 JSON-LD 的 `publisher_html miss` 自动降级为 `unknown`，确保 LS 预览不出现误判 `invalid`。
2. **四等式离线核验**：① `manifest.json` + `逐条结果.jsonl`（UTF-8 无 BOM、LF 换行、`results_sha256`、`record_count`）；② `objects/` 与 `evidence/` 全量存在且 SHA-256/字节数精确匹配、零孤儿文件与符号链接；③ `channels`/`probes`/`references`/`bindings` 内部引用闭合且全为脱敏公开 `https://` URL；④ 原始 ZIP 完整性与 `member_sha256` 逐项复核。
