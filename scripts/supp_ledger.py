"""Global supplement state ledger, likelihood classifier, interleaving, and DAG router (A1-A3 / B1-B3)."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from supp_common import OPEN_SUPP_PUBLISHERS, read_json, read_jsonl, utc_now, write_json

VALID_BUCKETS = frozenset({"A1", "A2", "A3", "B1", "B2", "B3"})
VALID_FILTERS = ("default", "confirmed_likely", "all")

TERMINAL_REASONS = frozenset({
    "confirmed_no_supp",
    "prior_completed",
    "doi_not_found_404",
    "manual_no_doi",
})

NEXT_BUCKET_MAP: dict[tuple[str, str], str] = {
    ("A1", "epmc_zip_failed"): "B2",
    ("A2", "blocked_cf"): "B3",
    ("A2", "paywall"): "B2",
    ("A2", "fetch_failed"): "B2",
    ("B1", "not_entitled"): "B3",
    ("B1", "api_failed"): "B3",
    ("B1", "cdn_miss"): "B3",
    ("B2", "blocked_cf"): "B3",
    ("B2", "campus_not_recognized"): "B3",
    ("B2", "paywall"): "B3",
    ("B2", "fetch_failed"): "B3",
}

_OPEN_REPO_URL_TOKENS = (
    "figshare.com", "zenodo.org", "datadryad.org", "osf.io",
    "data.mendeley.com", "links.lww.com", "static-content.springer.com", "ars.els-cdn.com",
)
_NON_RESEARCH_TYPE_RE = re.compile(
    r"(?i)\b(?:editorial|letter|comment|commentary|erratum|corrigendum|correction|"
    r"news|retraction|retracted|meeting\s+abstract|conference\s+abstract|"
    r"published\s+erratum|book\s+review|biography|obituary|journal-issue)\b"
)
_NON_RESEARCH_TITLE_RE = re.compile(
    r"(?i)^(?:erratum|corrigendum|correction\s+to|retraction(?:\s+note)?|editorial|comment\s+on|reply\s+to|letter\s+to\s+the\s+editor)\s*[:.]"
)


def is_non_research_type(pub_type: str = "", title: str = "") -> bool:
    return bool(_NON_RESEARCH_TYPE_RE.search(pub_type or "") or _NON_RESEARCH_TITLE_RE.search((title or "").strip()))


def _has_open_repo_url(entry: dict[str, Any]) -> bool:
    all_urls = [*(entry.get("body_urls") or []), *(entry.get("relation_urls") or [])]
    return any(any(tok in str(u).lower() for tok in _OPEN_REPO_URL_TOKENS) for u in all_urls)


def classify_supp_likelihood(entry: dict[str, Any]) -> tuple[str, str]:
    """Classify Stage 0 supplement likelihood: CONFIRMED | LIKELY | UNLIKELY | UNKNOWN.

    Guardrail: never mark UNLIKELY solely from non-PMC Europe PMC hasSuppl=N when no body text was scanned.
    """
    epmc = entry.get("epmc") or {}
    body = entry.get("body") or {}
    body_urls = entry.get("body_urls") or []
    rel_urls = entry.get("relation_urls") or []

    reasons: list[str] = []
    if epmc.get("state") == "found":
        reasons.append("epmc_found")
    if body_urls:
        reasons.append("body_url")
    if rel_urls:
        reasons.append("crossref_relation")
    if reasons:
        return "CONFIRMED", "+".join(reasons)

    if body.get("state") == "found":
        src = body.get("source") or "pdf"
        return "LIKELY", f"body_clue_{src}"

    if body.get("state") == "miss":
        src = body.get("source") or "pdf"
        return "UNLIKELY", f"body_miss_{src}"

    if is_non_research_type(str(entry.get("pub_type") or ""), str(entry.get("title") or "")):
        return "UNLIKELY", "non_research_type"

    return "UNKNOWN", "no_body_text_and_no_metadata_hit"


def _matches_filter(likelihood: str, triage_filter: str) -> bool:
    lh = (likelihood or "UNKNOWN").upper()
    if triage_filter == "all":
        return True
    if triage_filter == "confirmed_likely":
        return lh in ("CONFIRMED", "LIKELY")
    return lh != "UNLIKELY"


def assign_initial_bucket(entry: dict[str, Any]) -> tuple[str, str]:
    """Return (initial_bucket, supp_likelihood) using LR-aligned A1-A3 / B1-B3 buckets."""
    likelihood, _ = classify_supp_likelihood(entry)
    epmc = entry.get("epmc") or {}
    pub = entry.get("publisher") or "Other"
    doi = entry.get("doi") or ""

    if epmc.get("package_url") or entry.get("pmcid"):
        return "A1", likelihood
    if _has_open_repo_url(entry) or (entry.get("relation_urls") or []):
        return "A2", likelihood
    if not doi and not entry.get("publisher_url"):
        return "A3", likelihood
    if pub in OPEN_SUPP_PUBLISHERS:
        return "A2", likelihood
    if pub == "Elsevier":
        return "B1", likelihood
    return "B2", likelihood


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


def next_queue(
    state_dir: Path,
    bucket: str,
    *,
    triage_filter: str = "default",
    canonical_only: bool = True,
) -> list[dict[str, Any]]:
    """Return active entries for `bucket`, skipping rescued, terminal, duplicates, and filtered rows."""
    master = load_master(state_dir)
    rescued = {r["uid"] for r in read_jsonl(state_dir / "supp_rescued.jsonl") if r.get("uid")}
    out = []
    for e in master.get("entries", []):
        uid = e["uid"]
        canon = e.get("canonical_uid") or uid
        if canonical_only and uid != canon:
            continue
        if e.get("current_bucket") != bucket:
            continue
        if e.get("terminal") or e.get("terminal_reason") or uid in rescued or canon in rescued:
            continue
        if not _matches_filter(e.get("supp_likelihood", "UNKNOWN"), triage_filter):
            continue
        out.append(e)
    return interleave_by_publisher(out)


def _next_bucket_for_failure(entry: dict[str, Any], from_bucket: str, reason: str) -> str:
    if from_bucket == "A1" and reason in ("epmc_no_supp", "epmc_unavailable", "epmc_zip_failed", "epmc_partial"):
        pub = entry.get("publisher") or "Other"
        if pub in OPEN_SUPP_PUBLISHERS or entry.get("body_urls") or entry.get("relation_urls"):
            return "A2"
        return "B1" if pub == "Elsevier" else "B2"
    return NEXT_BUCKET_MAP.get((from_bucket, reason), "")


def route_failures(state_dir: Path, from_bucket: str) -> dict[str, Any]:
    """One-way DAG routing matched strictly on (uid, from_bucket); mirrors duplicates and preserves deferred."""
    master = load_master(state_dir)
    rescued = {r["uid"] for r in read_jsonl(state_dir / "supp_rescued.jsonl") if r.get("uid")}
    attempts = read_jsonl(state_dir / "supp_attempts.jsonl")
    last_ev: dict[str, dict[str, Any]] = {}
    for ev in attempts:
        if ev.get("bucket") == from_bucket and ev.get("uid"):
            last_ev[ev["uid"]] = ev

    moved: Counter[str] = Counter()
    terminated: Counter[str] = Counter()
    canon_updates: dict[str, tuple[str, bool, str]] = {}
    entries = master.get("entries", [])
    for e in entries:
        uid = e["uid"]
        if uid != (e.get("canonical_uid") or uid):
            continue
        if e.get("current_bucket") != from_bucket or e.get("terminal") or e.get("terminal_reason") or uid in rescued:
            continue
        ev = last_ev.get(uid)
        if not ev:
            continue
        status = ev.get("status", "")
        reason = ev.get("reason", "")
        if status == "confirmed_no_supp" or reason in TERMINAL_REASONS:
            tr = reason or "confirmed_no_supp"
            e["terminal"] = True
            e["terminal_reason"] = tr
            canon_updates[uid] = (e["current_bucket"], True, tr)
            terminated[tr] += 1
        elif status == "failed":
            nxt = _next_bucket_for_failure(e, from_bucket, reason)
            if nxt:
                e["current_bucket"] = nxt
                canon_updates[uid] = (nxt, False, "")
                moved[nxt] += 1
    for e in entries:
        canon = e.get("canonical_uid") or e["uid"]
        if e["uid"] != canon and canon in canon_updates:
            e["current_bucket"], e["terminal"], e["terminal_reason"] = canon_updates[canon]
    save_master(state_dir, master)
    return {"from_bucket": from_bucket, "moved": dict(moved), "terminated": dict(terminated)}


def summarize(state_dir: Path) -> dict[str, Any]:
    master = load_master(state_dir)
    all_entries = master.get("entries", [])
    canonical = [e for e in all_entries if e["uid"] == (e.get("canonical_uid") or e["uid"])]
    rescued = {r["uid"] for r in read_jsonl(state_dir / "supp_rescued.jsonl") if r.get("uid")}
    buckets: Counter[str] = Counter()
    active_default: Counter[str] = Counter()
    likelihoods: Counter[str] = Counter()
    pubs: Counter[str] = Counter()
    terminals: Counter[str] = Counter()
    for e in canonical:
        uid = e["uid"]
        lh = e.get("supp_likelihood", "UNKNOWN")
        likelihoods[lh] += 1
        pubs[e.get("publisher", "Other")] += 1
        if uid in rescued:
            buckets["RESCUED"] += 1
        elif e.get("terminal") or e.get("terminal_reason"):
            tr = e.get("terminal_reason") or "terminal"
            terminals[tr] += 1
            buckets[f"TERM:{tr}"] += 1
        else:
            b = e.get("current_bucket", "?")
            buckets[b] += 1
            if _matches_filter(lh, "default"):
                active_default[b] += 1
    return {
        "total_rows": len(all_entries),
        "canonical_unique": len(canonical),
        "rescued_papers": len(rescued),
        "buckets": dict(buckets),
        "active_default_buckets": dict(active_default),
        "likelihoods": dict(likelihoods),
        "terminals": dict(terminals),
        "top_publishers": dict(pubs.most_common(12)),
    }
