---
name: supp-execute
description: >
  Dual-state batched supplementary material & protocol acquisition: Stage A (Proxy Mode:
  PMC AWS S3 Cloud + open publishers/repositories -> HANDOFF_SUPP_TO_STAGE_B.md) and Stage B
  (Campus/WebVPN Mode: Elsevier Retrieval API B1 + CDN 2-artifact probe + oncology publisher
  interleaving + ego-browser SB3 export/ingest). TRIGGER when: _state/supp_master.json is
  ready and user wants to run Stage A or Stage B supplement downloads.
---

# Supp-Execute — 第 2 步：双态批量抓附件与人机协同

## 技能导航卡
| 维度 | 说明 |
|---|---|
| **阶段 A（代理态）** | `scripts/supp_stage_a.py --work-dir <工作目录>`（一次性跑完 `SA1` PMC AWS S3 云桶 + `SA2` 开放出版商/仓储，生成 `HANDOFF_SUPP_TO_STAGE_B.md`）。 |
| **阶段 B（校园网态）** | 先用 `Literature-Rescue/scripts/probe_network.py` 验权，再在本地终端 / DSH 运行 `scripts/supp_stage_b.py --work-dir <工作目录> --mode campus`（或 `--mode webvpn --cookie-file ...`）。 |
| **人机协同（SB3）** | 导出 `ego_packet/EGO_SUPP_BRIEF.md` 交由 `ego-browser` 人工处理登录/验证码（严禁绕过 CAPTCHA），完成后运行 `supp_stage_b.py --work-dir <工作目录> --ingest-ego <ego_packet>` 验真回流。 |
| **完成标志 → 下一步** | 产出 `HANDOFF_SUPP_TO_STAGE_C.md` → 转交 `supp-deliver` 离线打包 `handoff-v1`。 |

## 安全与风控红线
- Elsevier B1：单线程 `4–8s`、前 3 篇全败熔断不提前误路由、日 `250`/单社 `45`/单轮 `60` 配额闸门；`NOT_ENTITLED` 自动转 `SA2_ELSEVIER_CDN`（HTTP 200 输出 2 件有序 JSON/映射证据，404 仅记 `unknown`）。
- 肿瘤专社 B2：覆盖 ASCO/JCO（直连 `/doi/suppl/` 抓 Protocol + Data Supplement）、NEJM、JAMA、LWW、OUP/AACR（Silverchair+Figshare）、Wiley/TandF；同社冷却 `≥35s`、2 篇 CF/未识别止损、未识别机构身份严禁判无附件。
- 全程还原公开 `https://` URL，证据落盘前清除校园代理主机、校名与凭据。
