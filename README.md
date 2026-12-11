# Literature-Supp-Rescue — 补充材料与方案批量获取套件

> 面向临床与生物医学文献的**独立通用、跨 Agent（Antigravity / Codex / Claude Code / DSH）** 补充材料（Supplementary Appendix / Data Supplement / Protocol & SAP）批量预判、双态抓取与 4 件套离线交付套件（采用 **Apache License 2.0**，上游归属见 [NOTICE](NOTICE)）。支持 `.bib` / `.xlsx` / `.csv` / `.tsv`（可无缝衔接 [Literature-Rescue](https://github.com/cHEn525s/Literature-Rescue) 产出的 `正文 PDF/`）。

## 一、核心流程（`A1–A3 / B1–B3` · 双态一次切网 · 已弃用 WebVPN）

![Literature-Supp-Rescue v1.0.0 工作流与操作模式](assets/fig_lsr_v1.0_workflow.png)

> 矢量原图：[assets/fig_lsr_v1.0_workflow.svg](assets/fig_lsr_v1.0_workflow.svg)

```text
[输入] .bib / .xlsx / .csv / .tsv（+ 可选 --pdf-dir 正文 PDF，原目录只读）
  ▼  代理态（开代理、关校园 VPN）
[Stage 0 · supp-triage]   读入去重 → 正文 PDF/PMC XML 线索扫描 + NCBI/EPMC + 题名补 DOI + Crossref relation + 文献类型筛查
                          → 输出四档预判 CONFIRMED / LIKELY / UNKNOWN / UNLIKELY 与 A1–A3 / B1–B3 初始桶
  ▼  不切网
[Stage A · supp-execute]  A1（PMC/EPMC/S3 云桶）→ A2（开放出版商/仓储/外链）→ 生成 HANDOFF_SUPP_TO_STAGE_B.md
  ══ 切 1 次网（① 真·校园内网关代理不开 EasyConnect；② 校外/宿舍关代理切 DSH 或关 TUN 留 Codex + 连 EasyConnect）══
[Stage B · supp-execute]  probe_network.py 验权 → B1（Elsevier API + 内置公开 CDN 第二跳）→ B2（多社轮转直连）
                          → B3（ego-browser 协同 / CARSI，--ingest-ego 验真回流）→ 生成 HANDOFF_SUPP_TO_STAGE_C.md
  ▼  纯本地离线
[Stage C · supp-deliver]  输出每组 4 件套（补充材料/{001}-{DOI}/、补充材料下载情况.xlsx、剩余待抓清单、下载日志.jsonl）
                          + final_reconciliation.csv + --verify-only 四等式验收
```

## 二、安装与三端同步（共享 `~/.scansci-pdf/venv`）

```powershell
# 1) 依赖与 vendor/jsd 导入自检（requests / bs4 / lxml / pymupdf / openpyxl / urllib3 / scansci_pdf）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/check_env.py

# 2) 一键注册到 AGY / Codex / Claude / DSH（DSH 为原生 bundle 联接，改完 SKILL.md 需重启 DSH）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/setup_kit.py --install --agents agy,codex,dsh

# 3) 运行离线单元测试
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" -m unittest discover -s tests -v
```

## 三、常用命令

```powershell
# Stage 0（代理态）：只读分诊与四档预判
python scripts/supp_triage.py --input "<文件或目录>" --pdf-dir "<可选正文PDF目录>" --work-dir "<独立工作目录>"

# Stage A（代理态）：A1 -> A2（--triage-filter: default 跳过 UNLIKELY | confirmed_likely | all）
python scripts/supp_stage_a.py --work-dir "<独立工作目录>" --triage-filter default

# Stage B（校园内网 / EasyConnect）：先验权再批跑（分流态可加 --skip-b2）
python ..\Literature-Rescue\scripts\probe_network.py
python scripts/supp_stage_b.py --work-dir "<独立工作目录>" --triage-filter default

# Stage B3（ego-browser 回流）
python scripts/supp_stage_b.py --work-dir "<独立工作目录>" --ingest-ego "<独立工作目录>\ego_packet"

# Stage C（纯离线）：生成 4 件套 + 四等式复核
python scripts/supp_deliver.py --work-dir "<独立工作目录>" --out-dir "<独立交付目录>"
python scripts/supp_deliver.py --verify-only "<独立交付目录>" --work-dir "<独立工作目录>"
```

## 四、节流与判定原则
- **无硬性篇数配额上限**，保留温和轮转、随机抖动、同社冷却与批次小憩（breather）：`B1` 单线程 `4–8s` + 每 30 篇休 `150s` + 前 3 篇熔断；`B2` 多社轮转 `8–16s` + 同社 `≥35s` + 每 20 篇休 `240s` + 2 篇止损；`B3` 按出版商 `10–22s` + 每 18 篇休 `180s`。
- **防漏与脱敏**：无正文 PDF 且无 PMC XML 时绝不凭非 PMC `hasSuppl=N` 判 `UNLIKELY`；仅显式无附件声明或同 DOI 空 `supplementaryMaterial: []` JSON-LD 才判 `确认无附件`；严禁自动绕过 CAPTCHA/Turnstile；日志保留公共 HTTPS URL 清洗。
