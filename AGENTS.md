# Literature-Supp-Rescue — 补充材料批量获取协作铁律

1. **原始输入目录全程只读**：支持 `.bib` / `.xlsx` / `.csv` / `.tsv`（及可选本地正文 PDF 目录 `--pdf-dir`），严禁修改用户原始输入文件；所有状态账本与暂存对象写入独立 `<工作目录>/_state/` 与 `_staging/`，Stage C 将每组 4 件套输出到独立新交付目录。
2. **Protocol + Supplementary Appendix 全量抓回**：不做相关性过滤，Protocol/SAP 与 Supplementary Appendix/Data Supplement 全部抓回；过滤正文 PDF、COI 声明、Visual Abstract 与 `.xml` 元数据壳。
3. **Agent 做指挥官，Python 跑整桶**：批量抓取统一调用 `scripts/{supp_triage,supp_stage_a,supp_stage_b,supp_deliver}.py`，中间 0 Token 消耗，逐条记录落盘 JSONL，对话只汇报精简统计摘要。
4. **Stage 0 四档预判提速，严守防漏红线**：`supp_triage.py` 按 `CONFIRMED / LIKELY / UNKNOWN / UNLIKELY` 分级，Stage A/B 默认 `--triage-filter default`（自动跳过 `UNLIKELY`）；**无正文 PDF 且无 PMC 全文 XML 时，严禁仅凭非 PMC `epmc.hasSuppl=N` 判 `UNLIKELY`**。
5. **双态一次切网、已弃用 WebVPN、无硬性篇数配额**：
   - 阶段 A（代理态）：一次跑完 Stage 0 → `A1`（PMC/EPMC/S3）→ `A2`（开放出版商/仓储）并生成 `HANDOFF_SUPP_TO_STAGE_B.md`；
   - 阶段 B（校园网态二场景：① 真·校园内网关代理不开 EasyConnect；② 校外/宿舍关 Clash 切 DSH 或关 TUN 留 Codex + 连 EasyConnect）：`B1`（Elsevier API `4–8s` + 每 30 篇休 150s + 前 3 篇熔断 + 内置公开 CDN 第二跳）→ `B2`（多社轮转 + `8–16s` + 同社 `≥35s` 冷却 + 每 20 篇休 240s + 2 篇止损）→ `B3`（`ego-browser` 协同，单篇 `10–22s` + 每 18 篇休 180s）；
   - 严禁使用 WebVPN 途径；严禁任何自动绕过 CAPTCHA/Turnstile 验证码的行为，人机验证交由 `ego-browser` 人工处理。
6. **状态语义严密**：仅当出版社页面完整加载（且已识别机构身份）并明示无附件或同 DOI 空 `supplementaryMaterial: []` JSON-LD 时才判 `确认无附件`（`terminal: true`）；404、CF 拦截或静默缺失记 `待核查(unknown)` / `暂缓(deferred)`，Stage 0 跳过项记 `预判无附件(未抓)` / `线索不足(未抓)`。
