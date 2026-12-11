"""Stage 0 CLI: generic read-only triage (.bib/.xlsx/.csv/.tsv), clue scan, metadata enrichment & A1-B3 bucketing."""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import requests

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from body_clues import scan_body_pdf
from epmc_client import batch_query_epmc, query_crossref_relations, recover_doi_by_title
from input_reader import load_generic_inputs
from supp_common import classify_publisher, norm_doi, utc_now, write_json
from supp_ledger import assign_initial_bucket, classify_supp_likelihood, save_master, summarize


def _build_session(proxy: str = "", contact_email: str = "research@example.org") -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": f"Literature-Supp-Rescue/1.0 (mailto:{contact_email})"})
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
        s.trust_env = False
    return s


def _build_entry(
    rec: dict[str, Any],
    body_res: dict[str, Any],
    epmc_res: dict[str, Any],
    rel_info: dict[str, Any],
) -> dict[str, Any]:
    doi = rec["doi"] or norm_doi(epmc_res.get("doi_recovered"))
    doi_source = rec.get("doi_source") or ("epmc" if (not rec["doi"] and doi) else ("input" if doi else ""))
    pub_url = rec["publisher_url"] or (epmc_res.get("publisher_urls") or [""])[0]
    pub = classify_publisher(doi, pub_url)
    eff_body = body_res
    if body_res["body_channel"].get("state") == "unknown" and isinstance(epmc_res.get("xml_body_scan"), dict):
        xml_scan = epmc_res["xml_body_scan"]
        if xml_scan["body_channel"].get("state") in ("found", "miss"):
            eff_body = xml_scan
    epmc_clean = {k: v for k, v in epmc_res.items() if k not in ("publisher_urls", "xml_body_scan")}
    rel_urls = list(rel_info.get("relation_urls") or [])
    pub_type = rec.get("pub_type") or rel_info.get("pub_type") or ""
    prior_done = str(rec.get("prior_completed") or "")
    entry: dict[str, Any] = {
        "uid": rec["uid"],
        "canonical_uid": rec.get("canonical_uid") or rec["uid"],
        "group": rec["group"],
        "source_path": rec["source_path"],
        "source_format": rec["source_format"],
        "row_index": rec["row_index"],
        "number": rec["number"],
        "cite_key": rec["cite_key"],
        "title": rec["title"],
        "author": rec["author"],
        "journal": rec["journal"],
        "year": rec["year"],
        "pub_type": pub_type,
        "doi": doi,
        "doi_recovered": bool(doi and not rec.get("raw_doi_valid")),
        "doi_source": doi_source,
        "pmid": rec["pmid"],
        "pmcid": epmc_clean.get("pmcid") or rec["pmcid"],
        "publisher": pub,
        "publisher_url": pub_url,
        "pdf_path": rec.get("pdf_path", ""),
        "pdf_sha256": rec.get("pdf_sha256", ""),
        "prior_completed": prior_done,
        "body": eff_body["body_channel"],
        "body_match_tier": eff_body["match_tier"],
        "body_clues": eff_body["clues"],
        "body_urls": eff_body["body_urls"],
        "relation_urls": rel_urls,
        "body_probe_facts": eff_body.get("probe_facts") or {},
        "epmc": epmc_clean,
        "terminal": False,
        "terminal_reason": "",
    }
    bucket, likelihood = assign_initial_bucket(entry)
    _, basis = classify_supp_likelihood(entry)
    entry["initial_bucket"] = bucket
    entry["current_bucket"] = bucket
    entry["supp_likelihood"] = likelihood
    entry["likelihood_basis"] = basis
    if prior_done:
        entry["terminal"] = True
        entry["terminal_reason"] = "prior_completed"
    elif bucket == "A3":
        entry["terminal"] = True
        entry["terminal_reason"] = "manual_no_doi"
    return entry


def _scan_one_body(rec: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    pdf_path = Path(rec["pdf_path"]) if rec.get("pdf_path") else Path()
    if not rec.get("pdf_path") or not pdf_path.is_file():
        return rec["uid"], {
            "body_channel": {"state": "unknown", "detail": "未提供匹配的本地正文 PDF", "pdf_sha256": "", "source": "none"},
            "match_tier": "none", "clues": [], "body_urls": [], "pdf_link_uris": [], "page_count": 0, "probe_facts": {},
        }
    return rec["uid"], scan_body_pdf(pdf_path, rec.get("pdf_sha256", ""))


def run_triage(
    inputs: list[str],
    work_dir: str,
    *,
    pdf_dirs: list[str] | None = None,
    skip_epmc: bool = False,
    skip_doi_recovery: bool = False,
    skip_relations: bool = False,
    offline: bool = False,
    workers: int = 4,
    proxy: str = "",
    contact_email: str = "research@example.org",
    recheck: bool = False,
) -> dict[str, Any]:
    if offline:
        skip_epmc = skip_doi_recovery = skip_relations = True
    manifest, recs = load_generic_inputs(inputs, pdf_dirs=pdf_dirs, recheck=recheck)
    for r in recs:
        r["raw_doi_valid"] = bool(r.get("doi"))
        r["doi_source"] = "input" if r.get("doi") else ""
    state_dir = Path(work_dir).expanduser().resolve() / "_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    sess = _build_session(proxy, contact_email)

    canonical_recs = [r for r in recs if r["uid"] == r["canonical_uid"]]
    if not skip_doi_recovery:
        for r in canonical_recs:
            if not r["doi"] and not r["pmid"] and r.get("title"):
                rd, src = recover_doi_by_title(sess, r["title"], r.get("year", ""), contact_email=contact_email)
                if rd:
                    r["doi"], r["doi_source"] = rd, src

    body_map: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 6))) as pool:
        for uid, res in pool.map(_scan_one_body, canonical_recs):
            body_map[uid] = res

    if skip_epmc:
        epmc_map = {
            r["uid"]: {"state": "unchecked", "detail": "已跳过 Europe PMC 查询",
                       "pmcid": r["pmcid"], "has_suppl_flag": "", "items": [],
                       "package_url": "", "publisher_urls": [], "doi_recovered": ""}
            for r in canonical_recs
        }
    else:
        no_pdf_uids = {r["uid"] for r in canonical_recs if body_map[r["uid"]]["body_channel"].get("state") == "unknown"}
        epmc_map = batch_query_epmc(sess, canonical_recs, xml_body_uids=no_pdf_uids)

    rel_map: dict[str, dict[str, Any]] = {}
    if not skip_relations:
        need_rel = [
            r["doi"] or norm_doi(epmc_map[r["uid"]].get("doi_recovered"))
            for r in canonical_recs
            if not r.get("prior_completed")
            and body_map[r["uid"]]["body_channel"].get("state") != "found"
            and epmc_map[r["uid"]].get("state") != "found"
        ]
        rel_map = query_crossref_relations(sess, need_rel, contact_email=contact_email)

    canon_entries: dict[str, dict[str, Any]] = {}
    for r in canonical_recs:
        er = epmc_map[r["uid"]]
        doi_eff = r["doi"] or norm_doi(er.get("doi_recovered"))
        canon_entries[r["uid"]] = _build_entry(r, body_map[r["uid"]], er, rel_map.get(doi_eff, {}))

    ordered: list[dict[str, Any]] = []
    for r in recs:
        ce = canon_entries[r["canonical_uid"]]
        if r["uid"] == r["canonical_uid"]:
            ordered.append(ce)
        else:
            dup = dict(ce)
            for k in ("uid", "group", "source_path", "source_format", "row_index", "number", "cite_key"):
                dup[k] = r[k]
            ordered.append(dup)

    master = {
        "schema_version": 2,
        "created_at": utc_now(),
        "inputs": [str(Path(x).expanduser().resolve()) for x in inputs],
        "pdf_dirs": [str(Path(x).expanduser().resolve()) for x in (pdf_dirs or [])],
        "entries": ordered,
    }
    write_json(state_dir / "manifest.json", manifest)
    save_master(state_dir, master)

    c_list = list(canon_entries.values())
    summary = {
        **summarize(state_dir),
        "input_files": len(manifest),
        "matched_body_pdfs": sum(1 for e in c_list if e["pdf_path"]),
        "xml_body_scanned": sum(1 for e in c_list if e["body"].get("source") == "pmc_xml"),
        "body_states": dict(Counter(e["body"]["state"] for e in c_list)),
        "body_urls_papers": sum(1 for e in c_list if e["body_urls"]),
        "relation_urls_papers": sum(1 for e in c_list if e["relation_urls"]),
        "epmc_states": dict(Counter(e["epmc"]["state"] for e in c_list)),
        "epmc_pmcid_count": sum(1 for e in c_list if e["pmcid"]),
        "doi_recovered_count": sum(1 for e in c_list if e.get("doi_recovered")),
    }
    write_json(state_dir / "triage_summary.json", summary)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage 0 read-only supplement triage (.bib/.xlsx/.csv/.tsv).")
    ap.add_argument("--input", action="append", required=True, help="Input .bib/.xlsx/.csv/.tsv file or directory (repeatable)")
    ap.add_argument("--pdf-dir", action="append", default=[], help="Optional directory containing local body PDFs (repeatable)")
    ap.add_argument("--work-dir", required=True, help="Independent working directory for _state/")
    ap.add_argument("--workers", type=int, default=4, help="Local PDF scan concurrency")
    ap.add_argument("--proxy", default="", help="Optional HTTP/SOCKS proxy URL")
    ap.add_argument("--contact-email", default="research@example.org", help="Contact email for Crossref/OpenAlex polite pool")
    ap.add_argument("--skip-epmc", action="store_true", help="Skip NCBI/Europe PMC lookup")
    ap.add_argument("--skip-doi-recovery", action="store_true", help="Skip title-based DOI recovery for No-DOI rows")
    ap.add_argument("--skip-relations", action="store_true", help="Skip Crossref supplementary relation lookup")
    ap.add_argument("--offline", action="store_true", help="Pure offline mode (skip all network requests)")
    ap.add_argument("--recheck", action="store_true", help="Ignore prior completed status in supplement Excel files")
    args = ap.parse_args()

    summary = run_triage(
        args.input, args.work_dir, pdf_dirs=args.pdf_dir,
        skip_epmc=args.skip_epmc, skip_doi_recovery=args.skip_doi_recovery,
        skip_relations=args.skip_relations, offline=args.offline,
        workers=args.workers, proxy=args.proxy, contact_email=args.contact_email, recheck=args.recheck,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
