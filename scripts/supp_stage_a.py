"""Stage A batch runner (Proxy Mode): A1 (PMC/EPMC/S3) -> A2 (Open Publishers/Repos) + Handoff B."""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import requests

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from open_publisher_fetcher import fetch_open_publisher
from pmc_fetcher import fetch_pmc_supplements
from supp_common import append_jsonl, preferred_python_exe, utc_now
from supp_ledger import VALID_FILTERS, next_queue, route_failures, summarize

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _make_session(proxy: str = "") -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    if proxy:
        s.proxies.update({"http": proxy, "https": proxy})
        s.trust_env = False
    return s


def _record_result(state_dir: Path, entry: dict[str, Any], bucket: str, source: str, res: dict[str, Any]) -> None:
    uid = entry["uid"]
    files = res.get("files") or []
    probes = res.get("probes") or []
    refs = res.get("references") or []
    append_jsonl(state_dir / "supp_attempts.jsonl", {
        "at": utc_now(), "uid": uid, "doi": entry.get("doi", ""),
        "publisher": entry.get("publisher", ""), "bucket": bucket, "source": source,
        "status": res["status"], "reason": res.get("reason", ""),
        "files_count": len(files), "refs_count": len(refs),
    })
    if probes or refs or files:
        append_jsonl(state_dir / "supp_evidence_log.jsonl", {
            "at": utc_now(), "uid": uid, "bucket": bucket, "source": source,
            "probes": probes, "references": refs, "files": files,
        })
    if res["status"] == "rescued" and files:
        append_jsonl(state_dir / "supp_rescued.jsonl", {
            "at": utc_now(), "uid": uid, "doi": entry.get("doi", ""),
            "publisher": entry.get("publisher", ""), "bucket": bucket, "source": source, "files": files,
        })


def _write_handoff_b(work_dir: Path, state_dir: Path, stage_a_stats: dict[str, Any], triage_filter: str) -> Path:
    snap = summarize(state_dir)
    b = snap["buckets"]
    ab = snap["active_default_buckets"]
    lh = snap["likelihoods"]
    py_exe = preferred_python_exe(SCRIPTS_DIR.parent)
    repo_root = SCRIPTS_DIR.parent
    lr_probe = repo_root.parent / "Literature-Rescue" / "scripts" / "probe_network.py"
    md = f"""# HANDOFF_SUPP_TO_STAGE_B — 阶段 A 封箱交接单

- **生成时间**：{utc_now()}
- **工作目录**：`{work_dir}`
- **状态账本**：`{state_dir}`
- **预判过滤档位**：`{triage_filter}`
- **Python 解释器**：`{py_exe}`

## 1. 阶段 A 战果与当前各桶分布（唯一规范题录）

| 指标 / 桶 | 总篇数 | 默认活跃（跳过 `UNLIKELY`） |
|---|---:|---:|
| 唯一规范题录（原始总行 {snap['total_rows']}） | {snap['canonical_unique']} | — |
| 已取回附件（`RESCUED`） | {snap['rescued_papers']} | — |
| 已确认无附件（`TERM:confirmed_no_supp`） | {b.get('TERM:confirmed_no_supp', 0)} | — |
| 历史已完成跳过（`TERM:prior_completed`） | {b.get('TERM:prior_completed', 0)} | — |
| `B1` 待抓（Elsevier API + 内置公开 CDN 回退） | {b.get('B1', 0)} | {ab.get('B1', 0)} |
| `B2` 待抓（校园 / EasyConnect 多社轮转直连） | {b.get('B2', 0)} | {ab.get('B2', 0)} |
| `B3` 待抓（`ego-browser` 浏览器人机协同 / CARSI） | {b.get('B3', 0)} | {ab.get('B3', 0)} |
| `A3` 无 DOI 终态（`TERM:manual_no_doi`） | {b.get('TERM:manual_no_doi', 0)} | — |

预判档位分布：`{json.dumps(lh, ensure_ascii=False)}`
阶段 A 执行统计：`{json.dumps(stage_a_stats, ensure_ascii=False)}`

## 2. 下一步（阶段 B · 二选一网络接入，已弃用 WebVPN）
- **场景 1（真·校园内网）**：彻底关闭 Clash/代理且不开 EasyConnect。
- **场景 2（校外 / 宿舍 + EasyConnect）**：彻底退出 Clash 切 **DSH**（备选：仅关 TUN 留 **Codex / 本地终端**），连接 EasyConnect。

```powershell
& "{py_exe}" "{lr_probe}"
& "{py_exe}" "{repo_root / 'scripts' / 'supp_stage_b.py'}" --work-dir "{work_dir}" --triage-filter {triage_filter}
```
"""
    out = work_dir / "HANDOFF_SUPP_TO_STAGE_B.md"
    out.write_text(md, encoding="utf-8")
    return out


def run_stage_a(work_dir: str, *, proxy: str = "", triage_filter: str = "default", delay: float = 0.6) -> dict[str, Any]:
    wdir = Path(work_dir).expanduser().resolve()
    state_dir = wdir / "_state"
    objects_dir = wdir / "_staging" / "objects"
    evidence_dir = wdir / "_staging" / "evidence"
    sess = _make_session(proxy)
    epmc_circuit: dict[str, Any] = {"fails": 0, "tripped": False}
    stats: dict[str, Any] = {"A1": Counter(), "A2": Counter(), "files_saved": 0}

    # 1. A1 (EPMC / NCBI EFetch XML / PMC AWS S3)
    q1 = next_queue(state_dir, "A1", triage_filter=triage_filter)
    for entry in q1:
        res = fetch_pmc_supplements(sess, entry, objects_dir, evidence_dir, epmc_circuit)
        _record_result(state_dir, entry, "A1", "pmc_s3", res)
        stats["A1"][f"{res['status']}:{res.get('reason','')}"] += 1
        stats["files_saved"] += len(res.get("files") or [])
        time.sleep(delay)
    route_a1 = route_failures(state_dir, "A1")

    # 2. A2 (Open publishers, body_urls & Crossref relation_urls — includes items routed out of A1)
    q2 = next_queue(state_dir, "A2", triage_filter=triage_filter)
    for entry in q2:
        res = fetch_open_publisher(sess, entry, objects_dir, evidence_dir, proxy=proxy)
        _record_result(state_dir, entry, "A2", "open_direct", res)
        stats["A2"][f"{res['status']}:{res.get('reason','')}"] += 1
        stats["files_saved"] += len(res.get("files") or [])
        time.sleep(delay)
    route_a2 = route_failures(state_dir, "A2")

    clean_stats = {"triage_filter": triage_filter, "A1": dict(stats["A1"]), "A2": dict(stats["A2"]),
                   "files_saved": stats["files_saved"], "epmc_zip_tripped": epmc_circuit["tripped"],
                   "route_a1": route_a1, "route_a2": route_a2}
    handoff = _write_handoff_b(wdir, state_dir, clean_stats, triage_filter)
    return {"stage_a": clean_stats, "summary": summarize(state_dir), "handoff_b": str(handoff)}


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage A open-source supplementary batch runner (A1 -> A2).")
    ap.add_argument("--work-dir", required=True, help="Independent work directory containing _state/")
    ap.add_argument("--proxy", default="", help="Optional HTTP/SOCKS proxy URL")
    ap.add_argument("--triage-filter", default="default", choices=VALID_FILTERS, help="Likelihood filter (default skips UNLIKELY)")
    ap.add_argument("--delay", type=float, default=0.6, help="Polite inter-request delay (seconds)")
    args = ap.parse_args()
    out = run_stage_a(args.work_dir, proxy=args.proxy, triage_filter=args.triage_filter, delay=args.delay)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
