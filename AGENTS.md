# Literature-Supp-Rescue — 补充材料批量获取协作铁律

1. **LS 目录全程只读**：严禁直接修改 Literature-Screen 项目内部目录；所有状态账本与暂存对象均写入独立 `<工作目录>/_state/` 与 `_staging/`，Stage C 仅产出标准 `literature-screen.supplement-handoff.v1` 交接目录。
2. **Protocol + Supplementary Appendix 全量抓回**：不替 LS 做相关性过滤，Protocol/SAP 与 Supplementary Appendix/Data Supplement 全部入包，由 LS 原生 AI 判读；过滤正文 PDF、COI 声明与 Visual Abstract。
3. **Agent 做指挥官，Python 跑整桶**：批量抓取统一调用 `scripts/{supp_triage,supp_stage_a,supp_stage_b,supp_deliver}.py`，中间 0 Token 消耗，逐条记录落盘 JSONL。
4. **双态一次切网与柔和防风控**：Stage 0 + Stage A 在代理态一次跑完并生成 `HANDOFF_SUPP_TO_STAGE_B.md`；Stage B 在校园网态串行执行（Elsevier `4–8s` + 前 3 篇熔断、多社轮转 + 同社 `≥35s` 冷却 + 2 篇止损 + 日 `250`/单社 `45`/单轮 `60` 配额闸门）。**不在受限代理环境中盲跑校园网实盘。**
5. **冻结 `handoff-v1` 证据红线**：
   - WebVPN/CARSI/代理 URL 必须还原为公开 `https://` 地址，清除校名/代理主机/凭据/Cookie；
   - `publisher_cdn` 200 必须附 2 件有序证据（`cdnResponse` JSON + `{doi, pii}` 映射），404 仅记 `unknown` 绝不判 `miss`；
   - `publisher_html` 仅附件区明示无附件或同 DOI 空 `supplementaryMaterial: []` JSON-LD 才允许判 `miss`，静默缺失一律记 `unknown`；
   - 严禁任何自动绕过 CAPTCHA/Turnstile 验证码的行为，人机验证交由 `ego-browser` 人工处理。
