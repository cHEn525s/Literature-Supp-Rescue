"""Global supplement state ledger, publisher interleaving, and DAG bucket router."""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from supp_common import OPEN_SUPP_PUBLISHERS, read_json, read_jsonl, utc_now, write_json

TERMINAL_REASONS = frozenset({
    "confirmed_no_supp",
    "already_complete_in_ls",
    "doi_not_found_404",
    "manual_no_doi",
})

NEXT_BUCKET_MAP: dict[tuple[str, str], str] = {
    ("SA1_EPMC_ZIP", "epmc_zip_failed"): "SB2_CAMPUS_DIRECT",
    ("SA2_OPEN_DIRECT", "blocked_cf"): "SB3_EGO_BROWSER",
    ("SA2_OPEN_DIRECT", "paywall"): "SB2_CAMPUS_DIRECT",
    ("SA2_OPEN_DIRECT", "fetch_failed"): "SB2_CAMPUS_DIRECT",
    ("SB1_ELSEVIER_API", "not_entitled"): "SA2_ELSEVIER_CDN",
    ("SB1_ELSEVIER_API", "api_failed"): "SA2_ELSEVIER_CDN",
    ("SA2_ELSEVIER_CDN", "cdn_miss"): "SB3_EGO_BROWSER",
    ("SB2_CAMPUS_DIRECT", "blocked_cf"): "SB3_EGO_BROWSER",
    ("SB2_CAMPUS_DIRECT", "campus_not_recognized"): "SB3_EGO_BROWSER",
    ("SB2_CAMPUS_DIRECT", "paywall"): "SB3_EGO_BROWSER",
    ("SB2_CAMPUS_DIRECT", "fetch_failed"): "SB3_EGO_BROWSER",
}


_OPEN_REPO_URL_TOKENS = (
    "figshare.com", "zenodo.org", "datadryad.org", "osf.io",
    "data.mendeley.com", "links.lww.com", "static-content.springer.com", "ars.els-cdn.com",
)


def _has_open_repo_url(entry: dict[str, Any]) -> bool:
    return any(any(tok in str(u).lower() for tok in _OPEN_REPO_URL_TOKENS) for u in (entry.get("body_urls") or []))


def assign_initial_bucket(entry: dict[str, Any], *, recheck: bool = False) -> tuple[str, str]:
    """Return (initial_bucket, priority) for a triaged supplement entry."""
    if not recheck and entry.get("ls_supp_status") == "ready" and entry.get("ls_files_count", 0) > 0:
        return "ALREADY_DONE", "done"

    epmc = entry.get("epmc") or {}
    body = entry.get("body") or {}
    body_urls = entry.get("body_urls") or []
    pub = entry.get("publisher") or "Other"
    doi = entry.get("doi") or ""

    has_clue = (
        body.get("state") == "found"
        or epmc.get("state") == "found"
        or bool(body_urls)
        or bool(entry.get("ls_references"))
    )
    priority = "high" if has_clue else "verify"

    if epmc.get("package_url") or entry.get("pmcid"):
        return "SA1_EPMC_ZIP", priority if not epmc.get("package_url") else "high"
    if _has_open_repo_url(entry):
        return "SA2_OPEN_DIRECT", "high"
    if not doi and not entry.get("publisher_url"):
        return "MANUAL_NO_DOI", priority
    if pub in OPEN_SUPP_PUBLISHERS:
        return "SA2_OPEN_DIRECT", priority
    if pub == "Elsevier":
        return "SB1_ELSEVIER_API", priority
    return "SB2_CAMPUS_DIRECT", priority


def interleave_by_publisher(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Round-robin order across publishers to avoid hammering a single publisher."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in entries:
        groups[str(e.get("publisher") or "Other")].append(e)
    keys = sorted(groups.keys(), key=lambda k: -len(groups[k]))
    ordered: list[dict[str, Any]] = []
    idx = 0
    while True:
        added = False
        for k in keys:
            if idx < len(groups[k]):
                ordered.append(groups[k][idx])
                added = True
        if not added:
            break
        idx += 1
    return ordered


def load_master(state_dir: Path) -> dict[str, Any]:
    return read_json(state_dir / "supp_master.json")


def save_master(state_dir: Path, master: dict[str, Any]) -> None:
    master["updated_at"] = utc_now()
    write_json(state_dir / "supp_master.json", master)


def next_queue(state_dir: Path, bucket: str, *, priority: str = "all") -> list[dict[str, Any]]:
    """Return active entries for `bucket`, skipping rescued and terminal items."""
    master = load_master(state_dir)
    rescued = {r["source_id"] for r in read_jsonl(state_dir / "supp_rescued.jsonl") if r.get("source_id")}
    out = []
    for e in master.get("entries", []):
        if e.get("current_bucket") != bucket:
            continue
        if e.get("terminal_reason") or e["source_id"] in rescued:
            continue
        if priority != "all" and e.get("priority") != priority:
            continue
        out.append(e)
    return interleave_by_publisher(out)


def _next_bucket_for_failure(entry: dict[str, Any], from_bucket: str, reason: str) -> str:
    if from_bucket == "SA1_EPMC_ZIP" and reason in ("epmc_no_supp", "epmc_unavailable", "epmc_zip_failed", "epmc_partial"):
        pub = entry.get("publisher") or "Other"
        if pub in OPEN_SUPP_PUBLISHERS or entry.get("body_urls"):
            return "SA2_OPEN_DIRECT"
        return "SB1_ELSEVIER_API" if pub == "Elsevier" else "SB2_CAMPUS_DIRECT"
    return NEXT_BUCKET_MAP.get((from_bucket, reason), "")


def route_failures(state_dir: Path, from_bucket: str) -> dict[str, Any]:
    """One-way DAG routing matched strictly on (source_id, from_bucket); preserves deferred."""
    master = load_master(state_dir)
    attempts = read_jsonl(state_dir / "supp_attempts.jsonl")
    last_ev: dict[str, dict[str, Any]] = {}
    for ev in attempts:
        if ev.get("bucket") == from_bucket and ev.get("source_id"):
            last_ev[ev["source_id"]] = ev

    moved: Counter[str] = Counter()
    terminated: Counter[str] = Counter()
    for e in master.get("entries", []):
        sid = e["source_id"]
        if e.get("current_bucket") != from_bucket or e.get("terminal_reason"):
            continue
        ev = last_ev.get(sid)
        if not ev:
            continue
        status = ev.get("status", "")
        reason = ev.get("reason", "")
        if status == "confirmed_no_supp" or reason in TERMINAL_REASONS:
            e["terminal_reason"] = reason or "confirmed_no_supp"
            e["current_bucket"] = "DONE_CONFIRMED_NONE"
            terminated[e["terminal_reason"]] += 1
        elif status == "failed":
            nxt = _next_bucket_for_failure(e, from_bucket, reason)
            if nxt:
                e["current_bucket"] = nxt
                moved[nxt] += 1
    save_master(state_dir, master)
    return {"from_bucket": from_bucket, "moved": dict(moved), "terminated": dict(terminated)}


def summarize(state_dir: Path) -> dict[str, Any]:
    master = load_master(state_dir)
    entries = master.get("entries", [])
    rescued = {r["source_id"] for r in read_jsonl(state_dir / "supp_rescued.jsonl") if r.get("source_id")}
    buckets = Counter(e.get("current_bucket", "?") for e in entries)
    priorities = Counter(e.get("priority", "?") for e in entries)
    pubs = Counter(e.get("publisher", "?") for e in entries)
    terminals = Counter(e["terminal_reason"] for e in entries if e.get("terminal_reason"))
    return {
        "total": len(entries),
        "rescued_papers": len(rescued),
        "buckets": dict(buckets),
        "priorities": dict(priorities),
        "terminals": dict(terminals),
        "top_publishers": dict(pubs.most_common(12)),
    }
