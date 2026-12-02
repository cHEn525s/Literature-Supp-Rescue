"""Stage 0 CLI: read-only LS triage, enhanced oncology body scan, EPMC retry & bucketing."""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import requests

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from body_clues import scan_body_pdf
from epmc_client import batch_query_epmc
from ls_reader import load_ls_records, resolve_project_dir
from supp_common import classify_publisher, norm_doi, utc_now, write_json
from supp_ledger import assign_initial_bucket, save_master, summarize


def _build_session(proxy: str = "") -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": "Literature-Supp-Rescue/0.1 (oncology supplement triage)"})
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
        s.trust_env = False
    return s


def _build_entry(
    rec: dict[str, Any], body_res: dict[str, Any], epmc_res: dict[str, Any], *, recheck: bool
) -> dict[str, Any]:
    doi = rec["doi"] or norm_doi(epmc_res.get("doi_recovered"))
    pub_url = rec["ls_publisher_url"] or (epmc_res.get("publisher_urls") or [""])[0]
    pub = classify_publisher(doi, pub_url)
    entry: dict[str, Any] = {
        "source_id": rec["source_id"],
        "number": rec["number"],
        "title": rec["title"],
        "doi": doi,
        "doi_recovered_by_epmc": bool(not rec["doi"] and doi),
        "pmid": rec["pmid"],
        "pmcid": epmc_res.get("pmcid") or rec["ls_pmcid"],
        "year": rec["year"],
        "journal": rec["journal"],
        "publisher": pub,
        "publisher_url": pub_url,
        "decision": rec["decision"],
        "pdf_sha256": rec["pdf_sha256"],
        "ls_supp_status": rec["ls_supp_status"],
        "ls_files_count": rec["ls_files_count"],
        "ls_references": rec["ls_references"],
        "body": body_res["body_channel"],
        "body_match_tier": body_res["match_tier"],
        "body_clues": body_res["clues"],
        "body_urls": body_res["body_urls"],
        "body_probe_facts": body_res.get("probe_facts") or {},
        "epmc": {k: v for k, v in epmc_res.items() if k != "publisher_urls"},
        "terminal_reason": "",
    }
    bucket, priority = assign_initial_bucket(entry, recheck=recheck)
    entry["initial_bucket"] = bucket
    entry["current_bucket"] = bucket
    entry["priority"] = priority
    if bucket == "ALREADY_DONE":
        entry["terminal_reason"] = "already_complete_in_ls"
    elif bucket == "MANUAL_NO_DOI":
        entry["terminal_reason"] = "manual_no_doi"
    return entry


def _scan_one_body(rec: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    pdf_path = Path(rec["pdf_path"]) if rec["pdf_path"] else Path()
    cache_dir = Path(rec["text_cache_dir"]) if rec["text_cache_dir"] else None
    if not rec["pdf_sha256"]:
        return rec["source_id"], {
            "body_channel": {"state": "unknown", "detail": "暂无可核查的匹配正文", "pdf_sha256": ""},
            "match_tier": "none", "clues": [], "body_urls": [], "page_count": 0,
        }
    return rec["source_id"], scan_body_pdf(pdf_path, rec["pdf_sha256"], cache_dir)


def run_triage(
    ls_path: str, work_dir: str, *, scope: str = "include", skip_epmc: bool = False,
    workers: int = 4, proxy: str = "", recheck: bool = False,
) -> dict[str, Any]:
    proj_dir = resolve_project_dir(ls_path)
    meta, recs = load_ls_records(proj_dir, scope=scope)
    state_dir = Path(work_dir).expanduser().resolve() / "_state"
    state_dir.mkdir(parents=True, exist_ok=True)

    body_map: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 6))) as pool:
        for sid, res in pool.map(_scan_one_body, recs):
            body_map[sid] = res

    if skip_epmc:
        epmc_map = {
            r["source_id"]: {"state": "unchecked", "detail": "已跳过 Europe PMC 查询",
                             "pmcid": r["ls_pmcid"], "has_suppl_flag": "", "items": [],
                             "package_url": "", "publisher_urls": [], "doi_recovered": ""}
            for r in recs
        }
    else:
        epmc_map = batch_query_epmc(_build_session(proxy), recs)

    ordered = [_build_entry(r, body_map[r["source_id"]], epmc_map[r["source_id"]], recheck=recheck) for r in recs]
    master = {
        "schema_version": 1,
        "created_at": utc_now(),
        "ls_project_dir": str(proj_dir),
        "ls_project_id": meta.get("project_id", ""),
        "ls_project_name": meta.get("name", ""),
        "scope": scope,
        "entries": ordered,
    }
    save_master(state_dir, master)

    body_tiers = Counter(e["body_match_tier"] for e in ordered)
    body_states = Counter(e["body"]["state"] for e in ordered)
    epmc_states = Counter(e["epmc"]["state"] for e in ordered)
    summary = {
        **summarize(state_dir),
        "ls_project": f"{meta.get('name')} ({meta.get('project_id')})",
        "scope": scope,
        "body_states": dict(body_states),
        "body_match_tiers": dict(body_tiers),
        "body_urls_papers": sum(1 for e in ordered if e["body_urls"]),
        "epmc_states": dict(epmc_states),
        "epmc_pmcid_count": sum(1 for e in ordered if e["pmcid"]),
        "epmc_zip_count": sum(1 for e in ordered if e["epmc"].get("package_url")),
        "doi_recovered_count": sum(1 for e in ordered if e.get("doi_recovered_by_epmc")),
    }
    write_json(state_dir / "triage_summary.json", summary)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 0 read-only LS supplement triage.")
    ap.add_argument("--ls-project", required=True, help="LS workspace root or project folder")
    ap.add_argument("--work-dir", required=True, help="Independent working directory for _state/")
    ap.add_argument("--scope", default="include", choices=("include", "include_pending", "ai_include"))
    ap.add_argument("--workers", type=int, default=4, help="Polite EPMC query concurrency")
    ap.add_argument("--proxy", default="", help="Optional HTTP/SOCKS proxy URL")
    ap.add_argument("--skip-epmc", action="store_true", help="Offline mode: skip Europe PMC requests")
    ap.add_argument("--recheck", action="store_true", help="Include entries already marked ready in LS")
    args = ap.parse_args()

    summary = run_triage(
        args.ls_project, args.work_dir, scope=args.scope,
        skip_epmc=args.skip_epmc, workers=args.workers, proxy=args.proxy, recheck=args.recheck,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
