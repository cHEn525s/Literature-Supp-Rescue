"""Stage A batch runner (Proxy Mode): SA1 (PMC/EPMC) -> SA2 (Open Publishers/Repos) + Handoff B."""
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
from supp_common import append_jsonl, utc_now
from supp_ledger import next_queue, route_failures, summarize

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _make_session(proxy: str = "") -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    if proxy:
        s.proxies.update({"http": proxy, "https": proxy})
        s.trust_env = False
    return s


def _record_result(state_dir: Path, entry: dict[str, Any], bucket: str, res: dict[str, Any]) -> None:
    sid = entry["source_id"]
    files = res.get("files") or []
    probes = res.get("probes") or []
    refs = res.get("references") or []
    append_jsonl(state_dir / "supp_attempts.jsonl", {
        "at": utc_now(), "source_id": sid, "doi": entry.get("doi", ""),
        "publisher": entry.get("publisher", ""), "bucket": bucket,
        "status": res["status"], "reason": res.get("reason", ""),
        "files_count": len(files), "refs_count": len(refs),
    })
    if probes or refs or files:
        append_jsonl(state_dir / "supp_evidence_log.jsonl", {
            "at": utc_now(), "source_id": sid, "bucket": bucket,
            "probes": probes, "references": refs, "files": files,
        })
    if res["status"] == "rescued" and files:
        append_jsonl(state_dir / "supp_rescued.jsonl", {
            "at": utc_now(), "source_id": sid, "doi": entry.get("doi", ""),
            "publisher": entry.get("publisher", ""), "bucket": bucket, "files": files,
        })


def _write_handoff_b(work_dir: Path, state_dir: Path, stage_a_stats: dict[str, Any]) -> Path:
    snap = summarize(state_dir)
    b = snap["buckets"]
    py_exe = sys.executable
    repo_root = SCRIPTS_DIR.parent
    md = f"""# HANDOFF_SUPP_TO_STAGE_B — 阶段 A 封箱交接单

- **生成时间**：{utc_now()}
- **工作目录**：`{work_dir}`
- **状态账本**：`{state_dir}`
- **Python 解释器**：`{py_exe}`

## 1. 阶段 A 战果与当前各桶分布

| 指标 / 桶 | 篇数 |
|---|---:|
| 总纳入队列 | {snap['total']} |
| 阶段 A 已取齐附件（`rescued_papers`） | {snap['rescued_papers']} |
| 已验明无附件（`DONE_CONFIRMED_NONE`） | {b.get('DONE_CONFIRMED_NONE', 0)} |
| `SB1_ELSEVIER_API` 待抓（Elsevier Retrieval API） | {b.get('SB1_ELSEVIER_API', 0)} |
| `SB2_CAMPUS_DIRECT` 待抓（校园网 / 肿瘤专社轮转） | {b.get('SB2_CAMPUS_DIRECT', 0)} |
| `SB3_EGO_BROWSER` 待抓（强反爬 / `ego-browser` 协同） | {b.get('SB3_EGO_BROWSER', 0)} |
| `MANUAL_NO_DOI`（无 DOI） | {b.get('MANUAL_NO_DOI', 0)} |

阶段 A 执行统计：`{json.dumps(stage_a_stats, ensure_ascii=False)}`

## 2. 下一步（阶段 B · 校园网态，全流程仅切 1 次网）
1. 切入真·校园内网或关闭 Clash TUN + 连接 EasyConnect；
2. 先用 `Literature-Rescue/scripts/probe_network.py` 验权，再运行 `Literature-Supp-Rescue/scripts/supp_stage_b.py`：
```powershell
& "{py_exe}" "{repo_root / 'scripts' / 'supp_stage_b.py'}" --work-dir "{work_dir}"
```
"""
    out = work_dir / "HANDOFF_SUPP_TO_STAGE_B.md"
    out.write_text(md, encoding="utf-8")
    return out


def run_stage_a(work_dir: str, *, proxy: str = "", priority: str = "all", delay: float = 0.6) -> dict[str, Any]:
    wdir = Path(work_dir).expanduser().resolve()
    state_dir = wdir / "_state"
    objects_dir = wdir / "_staging" / "objects"
    evidence_dir = wdir / "_staging" / "evidence"
    sess = _make_session(proxy)
    epmc_circuit: dict[str, Any] = {"fails": 0, "tripped": False}
    stats: dict[str, Any] = {"SA1": Counter(), "SA2": Counter(), "files_saved": 0}

    # 1. SA1_EPMC_ZIP
    q1 = next_queue(state_dir, "SA1_EPMC_ZIP", priority=priority)
    for entry in q1:
        res = fetch_pmc_supplements(sess, entry, objects_dir, evidence_dir, epmc_circuit)
        _record_result(state_dir, entry, "SA1_EPMC_ZIP", res)
        stats["SA1"][f"{res['status']}:{res.get('reason','')}"] += 1
        stats["files_saved"] += len(res.get("files") or [])
        time.sleep(delay)
    route_sa1 = route_failures(state_dir, "SA1_EPMC_ZIP")

    # 2. SA2_OPEN_DIRECT (includes Springer/Nature/Frontiers routed out of SA1!)
    q2 = next_queue(state_dir, "SA2_OPEN_DIRECT", priority=priority)
    for entry in q2:
        res = fetch_open_publisher(sess, entry, objects_dir, evidence_dir, proxy=proxy)
        _record_result(state_dir, entry, "SA2_OPEN_DIRECT", res)
        stats["SA2"][f"{res['status']}:{res.get('reason','')}"] += 1
        stats["files_saved"] += len(res.get("files") or [])
        time.sleep(delay)
    route_sa2 = route_failures(state_dir, "SA2_OPEN_DIRECT")

    clean_stats = {"SA1": dict(stats["SA1"]), "SA2": dict(stats["SA2"]),
                   "files_saved": stats["files_saved"], "epmc_zip_tripped": epmc_circuit["tripped"],
                   "route_sa1": route_sa1, "route_sa2": route_sa2}
    handoff = _write_handoff_b(wdir, state_dir, clean_stats)
    return {"stage_a": clean_stats, "summary": summarize(state_dir), "handoff_b": str(handoff)}


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage A open-source supplementary batch runner.")
    ap.add_argument("--work-dir", required=True, help="Independent work directory containing _state/")
    ap.add_argument("--proxy", default="", help="Optional HTTP/SOCKS proxy URL")
    ap.add_argument("--priority", default="all", choices=("all", "high", "verify"))
    ap.add_argument("--delay", type=float, default=0.6, help="Polite inter-request delay (seconds)")
    args = ap.parse_args()
    out = run_stage_a(args.work_dir, proxy=args.proxy, priority=args.priority, delay=args.delay)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
