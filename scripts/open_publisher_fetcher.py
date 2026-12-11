"""SA2 open-supplement publisher & external repository fetcher (powered by vendor/jsd)."""
from __future__ import annotations

import re
import sys
import tempfile
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

from evidence_store import (
    inspect_zip_members,
    make_probe,
    public_https_url,
    sanitize_html_evidence,
    sha256_bytes,
    store_artifact,
    store_json_evidence,
)
from supp_common import norm_doi

JSD_DIR = Path(__file__).resolve().parent.parent / "vendor" / "jsd"
if str(JSD_DIR) not in sys.path:
    sys.path.insert(0, str(JSD_DIR))

from repository_resolver import expand_repository_candidates, iter_download_fallback_routes  # noqa: E402
from supp_finder import (  # noqa: E402
    Candidate,
    _is_empty_spa_shell,
    find_all_candidates,
    is_blocked_page,
    validate_downloaded_file,
)

_UNRESOLVED_SUPP_CTRL_RE = re.compile(r"(?i)(?:supplement|supporting|appendix|additional\s+file|data\s+supplement)")
_NON_SUPP_URL_RE = re.compile(
    r"(?i)(?:/content/pdf/10\.|/article-pdf/|/doi/(?:e?pdf|pdfdirect)/|/pdfft\b|"
    r"/subjects/|/topics?/|/keywords?/|/search\?)"
)


def _is_false_positive_candidate(cand: Candidate, doi: str) -> bool:
    u = str(cand.url or "")
    if _NON_SUPP_URL_RE.search(u):
        return True
    if doi:
        suffix = doi.split("/", 1)[-1].lower()
        if suffix and f"{suffix}.pdf" in u.lower() and "moesm" not in u.lower() and "suppl" not in u.lower():
            return True
    return False


def _verify_html_identity(html: str, entry: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """Verify landing HTML matches entry DOI or normalized title; returns (basis, matched_dict)."""
    soup = BeautifulSoup(html, "lxml")
    meta_dois: list[str] = []
    meta_titles: list[str] = []
    for tag in soup.find_all("meta"):
        k = (tag.get("name") or tag.get("property") or "").lower()
        v = str(tag.get("content") or "").strip()
        if not v:
            continue
        if k in ("citation_doi", "dc.identifier", "prism.doi", "doi"):
            d = norm_doi(v)
            if d:
                meta_dois.append(d)
        elif k in ("citation_title", "og:title", "dc.title"):
            meta_titles.append(v)

    exp_doi = norm_doi(entry.get("doi"))
    if exp_doi and exp_doi in meta_dois:
        matched: dict[str, str] = {"doi": exp_doi}
        if entry.get("title"):
            matched["title"] = entry["title"]
        return "doi", matched

    exp_title = re.sub(r"\W+", "", str(entry.get("title") or "").lower())
    if len(exp_title) >= 20:
        for t in meta_titles:
            if re.sub(r"\W+", "", t.lower()) == exp_title:
                return "title", {"title": entry["title"]}
    return "", {}


def _count_unresolved_controls(html: str) -> int:
    soup = BeautifulSoup(html, "lxml")
    count = 0
    for tag in soup.find_all(["button", "a"]):
        href = str(tag.get("href") or "").strip()
        if href and not href.startswith("#") and not href.lower().startswith("javascript:"):
            continue
        txt = " ".join(tag.get_text(" ", strip=True).split())
        if _UNRESOLVED_SUPP_CTRL_RE.search(txt):
            count += 1
    return count


def _download_candidate(
    session: requests.Session, cand: Candidate, body_sha: str, objects_dir: Path, referer: str
) -> dict[str, Any] | None:
    urls = [cand.url] + [u for u, _ in iter_download_fallback_routes(cand.url)]
    for u in urls:
        try:
            r = session.get(u, headers={"Referer": referer}, timeout=(8, 35), allow_redirects=True)
            if r.status_code != 200 or not r.content:
                continue
            digest = sha256_bytes(r.content)
            if body_sha and digest == body_sha:
                continue
            fname = cand.filename or Path(u.split("?", 1)[0]).name or "supplement.bin"
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td) / Path(fname).name
                tmp.write_bytes(r.content)
                ok, _ = validate_downloaded_file(str(tmp), content_bytes=r.content, headers=dict(r.headers))
                if not ok:
                    continue
            ctype = r.headers.get("content-type", "application/octet-stream")
            art = store_artifact(objects_dir, r.content, ctype)
            rec = {"sha256": art["sha256"], "bytes": art["bytes"], "name": Path(fname).name, "url": u}
            if Path(fname).suffix.lower() == ".zip" and r.content[:2] == b"PK":
                try:
                    rec["zip_members"] = inspect_zip_members(r.content)
                except Exception:
                    return None
            return rec
        except Exception:
            continue
    return None


def fetch_open_publisher(
    session: requests.Session,
    entry: dict[str, Any],
    objects_dir: Path,
    evidence_dir: Path,
    proxy: str = "",
) -> dict[str, Any]:
    """Fetch supplements from open-supplement publishers & body repository URLs via vendor/jsd."""
    body_sha = entry.get("pdf_sha256", "")
    probes: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []

    # 1. Try explicit external repository URLs extracted from body PDF first
    body_urls = list(dict.fromkeys([*(entry.get("body_urls") or []), *(entry.get("relation_urls") or [])]))
    if body_urls:
        seed = [Candidate(url=u, filename=Path(u.split("?", 1)[0]).name or "repo_file",
                          link_text=u, section="body_url", match_rule="body_url") for u in body_urls]
        expanded = expand_repository_candidates(seed, proxy=proxy or None)
        for idx, cand in enumerate(expanded, 1):
            rec = _download_candidate(session, cand, body_sha, objects_dir, cand.source_url or cand.url)
            if rec:
                pid = f"repo_{idx}"
                rid = f"repo_ref_{idx}"
                ev = store_json_evidence(evidence_dir, {"source_url": public_https_url(cand.url), "sha256": rec["sha256"], "name": rec["name"]})
                ident = {k: entry[k] for k in ("doi", "pmid", "pmcid", "title") if entry.get(k)}
                probes.append(make_probe(
                    probe_id=pid, channel="repository", method="repository_html", outcome="found",
                    facts={"matched": ident, "locator": f"body_url:{idx}", "label": rec["name"]},
                    request_url=cand.url, final_url=rec["url"], http_status=200, evidence=[ev],
                ))
                references.append({"id": rid, "channel": "repository", "name": rec["name"],
                                   "url": public_https_url(rec["url"]), "probe_ids": [pid]})
                files.append({"sha256": rec["sha256"], "bytes": rec["bytes"], "name": rec["name"],
                              "probe_ids": [pid], "bindings": [{"ref_id": rid}]})
        if files:
            return {"status": "rescued", "reason": "ok", "probes": probes, "references": references, "files": files}

    # 2. Fetch open publisher landing page
    target_url = entry.get("publisher_url") or (f"https://doi.org/{entry['doi']}" if entry.get("doi") else "")
    if not target_url:
        return {"status": "failed", "reason": "fetch_failed", "probes": probes, "references": [], "files": []}
    try:
        resp = session.get(target_url, timeout=(8, 25), allow_redirects=True)
    except Exception as exc:
        probes.append(make_probe(
            probe_id="pub_html_1", channel="publisher", method="publisher_html", outcome="unknown",
            facts={}, request_url=target_url, detail=f"网络请求失败: {type(exc).__name__}",
        ))
        return {"status": "failed", "reason": "fetch_failed", "probes": probes, "references": [], "files": []}

    if resp.status_code in (401, 403, 429) or is_blocked_page(resp.text):
        probes.append(make_probe(
            probe_id="pub_html_1", channel="publisher", method="publisher_html", outcome="unknown",
            facts={}, request_url=target_url, final_url=resp.url, http_status=resp.status_code,
            detail=f"页面受限或触发验证 (HTTP {resp.status_code})",
        ))
        return {"status": "failed", "reason": "blocked_cf", "probes": probes, "references": [], "files": []}

    if resp.status_code != 200:
        probes.append(make_probe(
            probe_id="pub_html_1", channel="publisher", method="publisher_html", outcome="unknown",
            facts={}, request_url=target_url, final_url=resp.url, http_status=resp.status_code,
            detail=f"出版社页面 HTTP {resp.status_code}",
        ))
        return {"status": "failed", "reason": "fetch_failed", "probes": probes, "references": [], "files": []}

    basis, matched = _verify_html_identity(resp.text, entry)
    if not basis:
        probes.append(make_probe(
            probe_id="pub_html_1", channel="publisher", method="publisher_html", outcome="unknown",
            facts={}, request_url=target_url, final_url=resp.url, http_status=200,
            detail="页面未能核对文章 DOI 或完整题名（可能为跳转页或登录壳）",
        ))
        return {"status": "failed", "reason": "blocked_cf", "probes": probes, "references": [], "files": []}

    diag = find_all_candidates(resp.text, resp.url, original_url=target_url)
    raw_cands = expand_repository_candidates(list(diag.candidates or []), proxy=proxy or None)
    cands = [c for c in raw_cands if not _is_false_positive_candidate(c, entry.get("doi", ""))]
    html_art = store_artifact(evidence_dir, sanitize_html_evidence(resp.text), "text/html")

    if not cands:
        soup = BeautifulSoup(resp.text, "lxml")
        unresolved = _count_unresolved_controls(resp.text)
        if _is_empty_spa_shell(soup, resp.text) or unresolved > 0:
            probes.append(make_probe(
                probe_id="pub_html_1", channel="publisher", method="publisher_html", outcome="unknown",
                facts={}, request_url=target_url, final_url=resp.url, http_status=200,
                detail=f"附件区存在未展开控件或 SPA 空壳 (unresolved={unresolved})",
            ))
            return {"status": "failed", "reason": "blocked_cf", "probes": probes, "references": [], "files": []}
        probes.append(make_probe(
            probe_id="pub_html_1", channel="publisher", method="publisher_html", outcome="miss",
            facts={"matched": matched, "identity_basis": basis, "surface": "publisher_article_fulltext",
                   "coverage": "complete_attachment_inventory", "unresolved_controls": 0, "reference_count": 0},
            request_url=target_url, final_url=resp.url, http_status=200, evidence=[html_art],
        ))
        return {"status": "confirmed_no_supp", "reason": "confirmed_no_supp", "probes": probes, "references": [], "files": []}

    probes.append(make_probe(
        probe_id="pub_html_1", channel="publisher", method="publisher_html", outcome="found",
        facts={"matched": matched, "locator": f"publisher_html:{len(cands)}_cands", "label": f"Publisher page {len(cands)} supplements"},
        request_url=target_url, final_url=resp.url, http_status=200, evidence=[html_art],
    ))
    for idx, cand in enumerate(cands, 1):
        rid = f"pub_ref_{idx}"
        rec_ref = {"id": rid, "channel": "publisher", "name": cand.filename or f"supp_{idx}",
                   "label": (cand.link_text or cand.filename or f"supp_{idx}")[:240],
                   "page": public_https_url(resp.url), "url": public_https_url(cand.url), "probe_ids": ["pub_html_1"]}
        references.append(rec_ref)
        fobj = _download_candidate(session, cand, body_sha, objects_dir, resp.url)
        if fobj:
            files.append({"sha256": fobj["sha256"], "bytes": fobj["bytes"], "name": fobj["name"],
                          "probe_ids": ["pub_html_1"], "bindings": [{"ref_id": rid}]})

    if files and len(files) == len(references):
        return {"status": "rescued", "reason": "ok", "probes": probes, "references": references, "files": files}
    return {"status": "failed", "reason": "fetch_failed", "probes": probes, "references": references, "files": files}
