# Literature-Supp-Rescue — 临床与肿瘤文献补充材料批量获取与 LS 交接套件

> 一套面向系统综述与临床试验（尤其是肿瘤 RCT）的**跨 Agent（Antigravity / Codex / Claude Code / DSH）** 补充材料（Supplementary Appendix / Data Supplement / Protocol & SAP）批量核查、双态抓取与 `Literature-Screen` (`literature-screen.supplement-handoff.v1`) 离线打包校验套件。采用 **Apache License 2.0** 开源（保留 [NOTICE](NOTICE) 上游归属声明），不绑定特定高校，本地私有配置零泄露。

---

## 一、解决什么痛点？

| 常见痛点 | 传统做法的问题 | Literature-Supp-Rescue 的解法 |
|---|---|---|
| **正文附件线索漏检** | 通用正则只认 `Supplementary Table`，漏掉肿瘤顶刊常用的 `Data Supplement`、`eTable`、`Supplement 1`、`appendix pp`、PDF 嵌入外链 | 内置冻结版 `ls-body-clue-v2-oncology` 逐页扫描 + PDF 注释 URI 扫描 + 标准 `text_digest`，高召回低误报 |
| **PMC 接口老化与 EPMC 超时** | 旧 `oa.fcgi` 已下线，国内代理下 `www.ebi.ac.uk` 经常超时 | 前置 NCBI `idconv` 补 `PMCID`，短超时尝试 Europe PMC 后自动回落 **NCBI EFetch XML + 官方 AWS S3 PMC 云桶 (`pmc-oa-opendata`)** |
| **肿瘤专社反爬与混抓正文** | ASCO/AACR/OUP/JAMA/NEJM 常带 Cloudflare，盲抓易混入正文 PDF、COI 声明、Visual Abstract 或 Elsevier `.xml` 元数据壳 | **双态一次切网 + 专社提取器**：校园网下 Elsevier Retrieval API 极速收割；代理态下用 `ego-browser` 协同收割 ASCO/AACR/OUP/JAMA/NEJM（同时抓 Protocol + Appendix，严禁自动绕过验证码） |
| **直接改写 LS 目录风险高** | 外部脚本直接写 LS 数据库容易破坏裁决状态与交付门禁 | **LS 目录全程只读**：独立工作目录落盘 `_state/` + `_staging/`，Stage C 仅产出冻结 `handoff-v1` 交接包，经四等式离线校验后由 LS 桌面端预览并事务导入 |

---

## 二、整体工作流（外采内审 · 全流程最多切 1 次网）

```mermaid
flowchart LR
  LS["LS 项目目录 (全程只读)"] --> S0["Stage 0: supp_triage.py<br/>肿瘤正文复扫 + idconv + 分桶"]
  S0 --> SA["Stage A (代理态): supp_stage_a.py<br/>PMC AWS S3 + 开放出版商"]
  SA --> SB1["Stage B1 (切 1 次校园网/VPN)<br/>elsevier_supp_b1.py API + CDN"]
  SB1 --> SB2["Stage B2/B3 (代理态 + ego-browser)<br/>ASCO / AACR / OUP / JAMA / NEJM<br/>--ingest-ego 验真回流"]
  SB2 --> SC["Stage C (纯离线): supp_deliver.py<br/>handoff-v1 打包 + Schema 四等式校验"]
  SC --> IMP["LS 桌面端「补充材料中心」<br/>导入外部交接包 → AI 判读 → 人工审阅"]
```

---

## 三、仓库目录与三大技能速查

| 顺序 | 技能名称 | 对应脚本 | 核心职责 |
|---|---|---|---|
| **第 1 步** | `supp-triage` | `scripts/supp_triage.py` | 只读读取 LS 队列，运行肿瘤正文复扫与 `idconv`/EPMC 补全，生成 `_state/supp_master.json` |
| **第 2 步** | `supp-execute` | `scripts/supp_stage_a.py`<br>`scripts/supp_stage_b.py` | 阶段 A 清 PMC 云桶与开放源；阶段 B 跑 Elsevier Retrieval API/CDN、肿瘤专社轮转及 `ego-browser` 导出与 `--ingest-ego` 验真回流 |
| **第 3 步** | `supp-deliver` | `scripts/supp_deliver.py` | 自动审计探针与附件格式、打包冻结版 `handoff-v1` 目录并执行四等式 + Draft 2020-12 Schema 校验 |

```text
Literature-Supp-Rescue/
├── LICENSE / NOTICE                    # Apache 2.0 与上游 journal-supp-downloader 归属声明
├── AGENTS.md / plugin.json             # 跨 Agent 协作铁律与插件清单
├── vendor/jsd/                         # 上游 ZRyanX/journal-supp-downloader 核心解析模块
├── skills/
│   ├── supp-triage/SKILL.md            # Stage 0 只读分诊技能
│   ├── supp-execute/SKILL.md           # Stage A/B 双态批量抓取与人机协同技能
│   └── supp-deliver/SKILL.md           # Stage C handoff-v1 离线打包与校验技能
├── scripts/
│   ├── check_env.py / setup_kit.py     # 共享 venv 自检与一键跨 Agent 注册脚本
│   ├── ls_reader.py / body_clues.py / epmc_client.py / supp_ledger.py / supp_triage.py
│   ├── evidence_store.py / pmc_fetcher.py / open_publisher_fetcher.py / supp_stage_a.py
│   ├── oncology_extractors.py / elsevier_supp_b1.py / supp_stage_b.py
│   └── supp_deliver.py                 # Stage C 打包与四等式离线校验器
└── tests/                              # 12 项纯离线单元测试（标准库 unittest）
```

---

## 四、安装与环境配置

本套件与 [Literature-Rescue](https://github.com/cHEn525s/Literature-Rescue) 共享同一个 Python 3.11+ 虚拟环境（默认 `$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe`，macOS/Linux 为 `~/.scansci-pdf/venv/bin/python`）与本地私有高校预设（`../Literature-Rescue/presets/my_school.local.json`，不提交 Git）。

```powershell
# 1) 依赖与 vendor/jsd 导入自检（需要 requests / bs4 / lxml / pymupdf / urllib3 / scansci_pdf）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/check_env.py

# 2) 一键注册插件与 3 个 Skills 到 Antigravity（支持 --agents agy|codex|claude|auto）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/setup_kit.py --install --agents agy

# 3) 运行全部离线单元测试（12/12 PASS，0 网络请求）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" -m unittest discover -s tests -v
```

---

## 五、完整实操步骤

### 1. Stage 0 & Stage A（代理态：开代理、关校园 VPN）
```powershell
# 只读分诊 LS 项目（默认人工 include 队列；可选 include_pending / ai_include）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/supp_triage.py `
  --ls-project "<LS项目目录>" --work-dir "<独立工作目录>" --scope include

# 批量收割 PMC AWS S3 云桶 + 开放出版商，自动生成 HANDOFF_SUPP_TO_STAGE_B.md
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/supp_stage_a.py `
  --work-dir "<独立工作目录>"
```

### 2. Stage B1（全流程仅切 1 次校园网 / EasyConnect · 本地终端执行）
切入校园内网（彻底关闭 Clash/代理）或关闭 Clash **TUN 模式** + 连接 **EasyConnect** 后：
```powershell
# 先 10 秒验权（区分 FULL_CAMPUS 与 SPLIT_TUNNEL_ELSEVIER_ONLY）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" "..\Literature-Rescue\scripts\probe_network.py"

# 若为 FULL_CAMPUS：一次跑完 Elsevier API + CDN + 肿瘤专社 B2
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/supp_stage_b.py `
  --work-dir "<独立工作目录>" --mode campus

# 若为 SPLIT_TUNNEL_ELSEVIER_ONLY（宿舍分流常见）：只收割 Elsevier API + CDN，避免盲跑 B2
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/supp_stage_b.py `
  --work-dir "<独立工作目录>" --mode campus --skip-b2
```

### 3. Stage B2/B3（切回日常代理网络 · `ego-browser` 协同收割剩余高优）
断开 EasyConnect 切回日常网络，对剩余强反爬肿瘤专社（ASCO/JCO、AACR、OUP、JAMA、NEJM）通过 `ego-browser` 抓取并落盘到 `<独立工作目录>\ego_packet\downloads\<source_id>\`（同时写入公开 HTTPS `page_url` 到 `ego_packet\results.jsonl`；遇验证码暂停交由人工完成，**严禁绕过 CAPTCHA**），完成后一键独立验真回流：
```powershell
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/supp_stage_b.py `
  --work-dir "<独立工作目录>" --ingest-ego "<独立工作目录>\ego_packet"
```

### 4. Stage C（纯离线打包 `handoff-v1` 与四等式自检 → 导入 LS）
```powershell
# 打包并对照冻结 Schema 校验（自动剥离非附件 .xml 壳、规整 PMC S3 为逐引用 epmc_xml、过滤静默无依据 miss）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/supp_deliver.py `
  --work-dir "<独立工作目录>" --mode ready_only --schema "<handoff-v1.schema.json路径>"

# 独立复检已有交接包
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/supp_deliver.py `
  --verify-only "<交接包目录>" --schema "<handoff-v1.schema.json路径>"
```
校验返回 `"ok": true` 后，在 `Literature-Screen` 桌面端进入 **补充材料中心 → 导入外部交接包**，选择生成的交接包目录，预览全绿后点击确认导入，交由 LS 原生 AI 判读与人工审阅。

---

## 六、合规与防风控红线
- **柔和节流与配额闸门**：Elsevier API 单线程 `4–8s` + 前 3 篇全败熔断；校园直连多社轮转 + 同社 `≥35s` 冷却 + 2 篇止损；日上限 `250` / 单社 `45` / 单轮 `60`。
- **脱敏与证据可复核**：WebVPN/CARSI/代理 URL 均还原为公开 `https://` 地址，清除校名、代理主机、Token、Cookie 与 API Key；`publisher_cdn` 200 必须附 2 件有序证据（`cdnResponse` JSON + `{doi, pii}` 映射），404 仅记 `unknown`；`publisher_html` 仅显式声明无附件或同 DOI 空 JSON-LD 才允许记 `miss`。
- **上游致谢与协议**：本仓库采用 Apache License 2.0，核心解析器底座归属详见 [NOTICE](NOTICE)（上游 [ZRyanX/journal-supp-downloader](https://github.com/ZRyanX/journal-supp-downloader)）。
