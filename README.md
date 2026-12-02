# Literature-Supp-Rescue

面向肿瘤 RCT 与系统综述场景的**批量学术文献补充材料/方案核查、双态分桶抓取与 `Literature-Screen` (`handoff-v1`) 离线交付套件**。

- **开源协议**：Apache License 2.0（详见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)）
- **上游引擎底座**：复用 [ZRyanX/journal-supp-downloader](https://github.com/ZRyanX/journal-supp-downloader)（`vendor/jsd/`）的出版商附件解析器、外部仓储穿透与完整性质检能力
- **编排与防风控**：沿用 [Literature-Rescue](https://github.com/cHEn525s/Literature-Rescue) 的双态一次切网、全局 JSONL 状态账本、多社轮转柔和节流与 `ego-browser` 人机协同架构
- **共享运行环境**：统一复用 `$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe`（macOS/Linux 为 `~/.scansci-pdf/venv/bin/python`）与本地私有校网预设（`presets/my_school.local.json`，不提交 Git）

## 目录结构

```text
Literature-Supp-Rescue/
├── LICENSE / NOTICE                # Apache 2.0 与上游归属声明
├── AGENTS.md / plugin.json         # 跨 Agent 协作铁律与插件清单
├── vendor/jsd/                     # 上游 journal-supp-downloader 核心解析模块
├── scripts/
│   ├── check_env.py                # 共享 venv 依赖与 vendor/jsd 导入自检
│   ├── setup_kit.py                # 一键环境校验与 AGY/Codex/Claude 技能注册
│   ├── ls_reader.py / body_clues.py / epmc_client.py / supp_ledger.py / supp_triage.py
│   ├── evidence_store.py / pmc_fetcher.py / open_publisher_fetcher.py / supp_stage_a.py
│   ├── oncology_extractors.py / elsevier_supp_b1.py / supp_stage_b.py
│   └── supp_deliver.py             # Stage C handoff-v1 离线打包与四等式校验
├── skills/                         # 3 个镜像式 Skills（supp-triage / supp-execute / supp-deliver）
└── tests/                          # 12 项纯离线单元测试（unittest）
```

## 快速上手

```powershell
# 1) 环境检查与注册 AGY 插件
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/setup_kit.py --install --agents agy

# 2) 运行全量离线单元测试（12/12）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" -m unittest discover -s tests -v

# 3) Stage 0（只读分诊）-> Stage A（代理态 PMC 云桶/开放源）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/supp_triage.py --ls-project <LS项目目录> --work-dir <独立工作目录>
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/supp_stage_a.py --work-dir <独立工作目录>

# 4) Stage B（校园网态 Elsevier API / 肿瘤专社 / ego-browser 回流）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/supp_stage_b.py --work-dir <独立工作目录> --mode campus

# 5) Stage C（纯离线打包 handoff-v1 并校验）
& "$env:USERPROFILE\.scansci-pdf\venv\Scripts\python.exe" scripts/supp_deliver.py --work-dir <独立工作目录>
```
