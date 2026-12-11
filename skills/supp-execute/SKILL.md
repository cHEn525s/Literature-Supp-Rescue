---
name: supp-execute
description: >
  Dual-state batched supplementary material & protocol acquisition using LR-aligned
  buckets (A1-A3 / B1-B3): Stage A (Proxy Mode: A1 PMC AWS S3 + A2 open publishers/repos
  -> HANDOFF_SUPP_TO_STAGE_B.md) and Stage B (Campus/EasyConnect Mode, NO WebVPN, NO hard
  quota caps: B1 Elsevier API + built-in public CDN fallback, B2 publisher round-robin
  with cooldown & breather, B3 ego-browser export/ingest). TRIGGER when: _state/supp_master.json
  is ready and user wants to run Stage A or Stage B supplement downloads.
---

# Supp-Execute — 第 2 步：双态批量抓附件与人机协同

## 技能导航卡
| 维度 | 说明 |
|---|---|
| **阶段 A（代理态）** | `scripts/supp_stage_a.py --work-dir <工作目录> [--triage-filter default\|confirmed_likely\|all]`（跑完 `A1` PMC AWS S3 + `A2` 开放出版商/仓储，生成 `HANDOFF_SUPP_TO_STAGE_B.md`）。 |
| **阶段 B（校园网态二选一）** | ① 真·校园内网（关代理/Clash，不开 EasyConnect）；② 校外/宿舍 + EasyConnect（退 Clash 切 DSH，或仅关 TUN 留 Codex）。先跑 `Literature-Rescue/scripts/probe_network.py` 验权，再执行 `scripts/supp_stage_b.py --work-dir <工作目录> [--mode campus\|cdn_only] [--skip-b1] [--skip-b2] [--triage-filter default]`。 |
| **人机协同（`B3`）** | 导出 `ego_packet/EGO_SUPP_BRIEF.md`（可单跑 `--export-ego`）交 `ego-browser` 落盘到 `ego_packet/downloads/<uid>/` 并写 `results.jsonl`，完成后运行 `scripts/supp_stage_b.py --work-dir <工作目录> --ingest-ego <ego_packet>` 验真回流。 |
| **完成标志 → 下一步** | 产出 `HANDOFF_SUPP_TO_STAGE_C.md` → 转交 `supp-deliver` 纯离线生成 4 件套并验收。 |

## 核心规则与防风控红线
- **Agent 做指挥官，Python 跑整桶**：严禁循环逐篇抓取；所有进度写入 `_state/`，支持断点续跑。
- **预判过滤开关 `--triage-filter`**：默认 `default`（抓 `CONFIRMED + LIKELY + UNKNOWN`，跳过 `UNLIKELY`）；极速模式 `confirmed_likely`；全量兜底 `all`。
- **已弃用 WebVPN、无硬性篇数配额上限**（仅保留轮转、随机间隔、同社冷却与批次小憩 breather）：
  - **`B1`（Elsevier API + 内置 CDN 第二跳）**：单线程 `4–8s`、每 30 篇休眠 `150s`、前 3 篇硬失败熔断（不提前路由）；`not_entitled` / `api_failed` 在 `B1` 内自动补探 `ars.els-cdn.com`（`0.8s` 间隔，404 记 `unknown`），仍未命中再转 `B3`。
  - **`B2`（校园 / EasyConnect 多社轮转直连）**：覆盖 ASCO/JCO、NEJM、JAMA、LWW、OUP/AACR、Wiley、TandF、BMJ、Karger 等；若 `probe_network.py` 判为 `SPLIT_TUNNEL_ELSEVIER_ONLY`，建议加 `--skip-b2` 避免盲撞；默认 `8–16s`、同社冷却 `≥35s`、每 20 篇休眠 `240s`、2 篇 CF/未识别止损。
  - **`B3`（`ego-browser` 人机协同 / CARSI）**：按出版商串行 `10–22s`、每 18 篇休眠 `180s`；遇登录/CARSI 认证/Cloudflare 验证暂停交用户手动完成（**严禁自动绕过 CAPTCHA**）。
- **状态严密与全量附件**：Protocol/SAP 与 Supplementary Appendix 全量抓回，过滤正文 PDF、COI、Visual Abstract 与 `.xml` 壳；未识别机构身份或静默缺失严禁判 `确认无附件`。
