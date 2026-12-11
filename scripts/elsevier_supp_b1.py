"""B1 Elsevier Retrieval API serial runner with built-in public CDN fallback.

Safety & pacing guarantees:
- Never leaks API keys/insttokens into evidence or routes.
- Records ordered 2-artifact evidence (`cdnResponse` JSON + `{doi, pii}` mapping JSON) for `publisher_cdn`.
- Never emits `confirmed_no_supp` on `publisher_cdn` (404 -> `unknown`) or non-inventory article XML endpoints.
- Serial pacing (4-8s), breather pauses (30/150s), and first-3-fail preflight circuit breaker (no hard quota caps).
"""
from __future__ import annotations

import json
import random
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from evidence_store import (
    inspect_zip_members,
    make_probe,
    public_https_url,
    sha256_bytes,
    store_artifact,
    store_json_evidence,
)
from supp_common import append_jsonl, norm_doi, read_jsonl, utc_now
from supp_ledger import load_master, next_queue, route_failures, save_master

JSD_DIR = Path(__file__).resolve().parent.parent / "vendor" / "jsd"
if str(JSD_DIR) not in sys.path:
    sys.path.insert(0, str(JSD_DIR))

from supp_finder import validate_downloaded_file  # noqa: E402

ELSEVIER_API = "https://api.elsevier.com/content"
PII_RE = re.compile(r"^S[A-Z0-9]{16}$")
MMC_RE = re.compile(r"(mmc\d+(?:\.[a-z0-9]{1,6})?)", re.I)
CDN_EXTS = ("pdf", "docx", "xlsx", "zip")


def normalize_pii(raw: str | None) -> str:
    """Normalize ScienceDirect PII to canonical 17-char `^S[A-Z0-9]{16}$`."""
    s = str(raw or "").strip().upper()
    s = re.sub(r"^1-S2\.0-", "", s)
    s = re.sub(r"-?(?:MAIN|MAINEXT|MMC\d+).*$", "", s)
    s = re.sub(r"[^A-Z0-9]", "", s)
    return s if PII_RE.match(s) else ""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].split(":", 1)[-1].lower()


def _validate_and_store_file(
    content: bytes, filename: str, content_type: str, body_sha: str, objects_dir: Path
) -> dict[str, Any] | None:
    if not content:
        return None
    digest = sha256_bytes(content)
    if body_sha and digest == body_sha:
        return None
    clean_name = Path(filename or "supplement.bin").name
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / clean_name
        tmp.write_bytes(content)
        ok, _ = validate_downloaded_file(str(tmp), content_bytes=content, headers={"content-type": content_type})
        if not ok:
            return None
    art = store_artifact(objects_dir, content, content_type or "application/octet-stream")
    rec: dict[str, Any] = {"sha256": art["sha256"], "bytes": art["bytes"], "name": clean_name}
    if Path(clean_name).suffix.lower() == ".zip" and content[:2] == b"PK":
        try:
            rec["zip_members"] = inspect_zip_members(content)
        except Exception:
            return None
    return rec


def parse_elsevier_full_xml(xml_text: str) -> dict[str, Any]:
    """Extract DOI, PII, fulltext entitlement flag, and all `mmc` attachments from Elsevier XML."""
    info: dict[str, Any] = {
        "doi": "", "pii": "", "title": "", "canonical_url": "",
        "has_fulltext": False, "mmc_objects": [],
    }
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return info

    mmc_by_id: dict[str, dict[str, str]] = {}
    for el in root.iter():
        loc = _local(str(el.tag))
        txt = (el.text or "").strip()
        if loc == "doi" and not info["doi"] and txt:
            info["doi"] = norm_doi(txt)
        elif loc in ("pii", "pii-unformatted") and not info["pii"] and txt:
            p = normalize_pii(txt)
            if p:
                info["pii"] = p
        elif loc == "title" and not info["title"] and txt:
            info["title"] = " ".join(txt.split())
        elif loc in ("originaltext", "body", "sections"):
            info["has_fulltext"] = True
        elif loc == "link" and el.attrib.get("rel") == "scidir" and el.attrib.get("href"):
            info["canonical_url"] = public_https_url(el.attrib["href"])

        # Collect mmc attachment EIDs / locators (exclude main.pdf & figures gr/fx/ga)
        vals = [txt] + [str(v) for v in el.attrib.values()]
        for v in vals:
            low = v.lower()
            if "mmc" not in low or "main.pdf" in low or "mainext.pdf" in low:
                continue
            m = MMC_RE.search(v)
            if not m:
                continue
            mmc_token = m.group(1)
            mmc_id = mmc_token.split(".", 1)[0].lower()
            eid = v.strip() if v.strip().startswith("1-s2.0-") else ""
            fname = mmc_token if "." in mmc_token else f"{mmc_id}.pdf"
            if fname.lower().endswith(".xml"):
                continue
            cur = mmc_by_id.get(mmc_id)
            if not cur:
                mmc_by_id[mmc_id] = {
                    "eid": eid, "mmc": mmc_id, "filename": fname,
                    "label": f"Elsevier Supplement ({fname})",
                }
            else:
                if eid and not cur["eid"]:
                    cur["eid"] = eid
                if "." in mmc_token and cur["filename"] == f"{mmc_id}.pdf":
                    cur["filename"] = mmc_token
                    cur["label"] = f"Elsevier Supplement ({mmc_token})"

    info["mmc_objects"] = list(mmc_by_id.values())

    if info["pii"] and not info["canonical_url"]:
        info["canonical_url"] = f"https://www.sciencedirect.com/science/article/pii/{info['pii']}"
    for obj in info["mmc_objects"]:
        if info["pii"]:
            if not obj["eid"]:
                obj["eid"] = f"1-s2.0-{info['pii']}-{obj['filename']}"
            obj["cdn_url"] = f"https://ars.els-cdn.com/content/image/1-s2.0-{info['pii']}-{obj['filename']}"
    return info


def _elsevier_headers(api_key: str, insttoken: str = "", accept: str = "application/xml") -> dict[str, str]:
    h = {"X-ELS-APIKey": api_key, "Accept": accept}
    if insttoken:
        h["X-ELS-Insttoken"] = insttoken
    return h


def _store_cdn_pair(
    evidence_dir: Path, *, doi: str, pii: str, req_url: str, final_url: str,
    content_type: str, content_disposition: str | None, file_sha: str,
) -> list[dict[str, Any]]:
    """Build exact handoff-v1 ordered 2-artifact evidence for `publisher_cdn`."""
    cdn_meta = {
        "pii": pii,
        "identity_url": f"https://www.sciencedirect.com/science/article/pii/{pii}",
        "request_url": public_https_url(req_url),
        "final_url": public_https_url(final_url or req_url),
        "http_status": 200,
        "content_type": (content_type or "application/octet-stream").split(";", 1)[0].strip(),
        "content_disposition": content_disposition if content_disposition else None,
        "file_sha256": file_sha,
    }
    ev0 = store_json_evidence(evidence_dir, cdn_meta)
    ev1 = store_json_evidence(evidence_dir, {"doi": doi, "pii": pii})
    return [ev0, ev1]


def _fetch_pii_meta(session: requests.Session, doi: str, api_key: str, insttoken: str) -> str:
    """Resolve verified PII from Elsevier META view (works even when FULL is NOT_ENTITLED)."""
    if not api_key or not doi:
        return ""
    url = f"{ELSEVIER_API}/article/doi/{quote(doi, safe='')}?view=META"
    try:
        r = session.get(url, headers=_elsevier_headers(api_key, insttoken), timeout=(8, 20))
        if r.status_code == 200 and r.text:
            parsed = parse_elsevier_full_xml(r.text)
            if parsed["pii"] and (not parsed["doi"] or parsed["doi"] == norm_doi(doi)):
                return parsed["pii"]
    except Exception:
        pass
    return ""


def fetch_elsevier_api_supplements(
    session: requests.Session,
    entry: dict[str, Any],
    api_key: str,
    insttoken: str,
    objects_dir: Path,
    evidence_dir: Path,
) -> dict[str, Any]:
    """Fetch Elsevier supplements via Retrieval API FULL XML -> object/eid or CDN fallback."""
    doi = norm_doi(entry.get("doi"))
    body_sha = entry.get("pdf_sha256", "")
    if not doi or not doi.startswith("10.1016/"):
        return {"status": "failed", "reason": "api_failed", "probes": [], "references": [], "files": []}

    req_url = f"{ELSEVIER_API}/article/doi/{quote(doi, safe='')}?view=FULL"
    try:
        resp = session.get(req_url, headers=_elsevier_headers(api_key, insttoken), timeout=(8, 25))
    except Exception as exc:
        pr = make_probe(
            probe_id="els_api_1", channel="publisher", method="publisher_api", outcome="unknown",
            facts={}, request_url=req_url, detail=f"Elsevier API 网络异常: {type(exc).__name__}",
        )
        return {"status": "failed", "reason": "api_failed", "probes": [pr], "references": [], "files": []}

    if resp.status_code in (401, 403) or "AUTHORIZATION_ERROR" in resp.text or "NOT_ENTITLED" in resp.text:
        pii = _fetch_pii_meta(session, doi, api_key, insttoken) or entry.get("elsevier_pii", "")
        pr = make_probe(
            probe_id="els_api_1", channel="publisher", method="publisher_api", outcome="unknown",
            facts={}, request_url=req_url, final_url=resp.url, http_status=resp.status_code,
            detail=f"Elsevier API 无全文权限 (HTTP {resp.status_code})，转 B1 内置公开 CDN 探测",
        )
        return {"status": "failed", "reason": "not_entitled", "pii": pii, "probes": [pr], "references": [], "files": []}

    if resp.status_code != 200:
        pr = make_probe(
            probe_id="els_api_1", channel="publisher", method="publisher_api", outcome="unknown",
            facts={}, request_url=req_url, final_url=resp.url, http_status=resp.status_code,
            detail=f"Elsevier API HTTP {resp.status_code}",
        )
        return {"status": "failed", "reason": "api_failed", "probes": [pr], "references": [], "files": []}

    parsed = parse_elsevier_full_xml(resp.text)
    pii = parsed["pii"] or entry.get("elsevier_pii", "")
    matched: dict[str, str] = {"doi": doi}
    if entry.get("title"):
        matched["title"] = entry["title"]
    if parsed["doi"] and parsed["doi"] != doi:
        pr = make_probe(
            probe_id="els_api_1", channel="publisher", method="publisher_api", outcome="unknown",
            facts={}, request_url=req_url, final_url=resp.url, http_status=200,
            detail=f"Elsevier XML DOI 不一致 ({parsed['doi']} != {doi})",
        )
        return {"status": "failed", "reason": "api_failed", "probes": [pr], "references": [], "files": []}

    meta_ev = store_json_evidence(evidence_dir, {
        "doi": doi, "pii": pii, "canonical_url": parsed["canonical_url"],
        "article_url": parsed["canonical_url"],
        "has_fulltext": parsed["has_fulltext"], "mmc_count": len(parsed["mmc_objects"]),
        "attachments": [{"id": o["eid"], "name": o["filename"], "url": o.get("cdn_url", "")} for o in parsed["mmc_objects"]],
    })
    if not parsed["mmc_objects"]:
        detail = (
            "Elsevier FULL XML (200) 未发现 mmc 节点，转 B1 内置公开 CDN 复核（不自动签发无附件）"
            if parsed["has_fulltext"]
            else "Elsevier API 仅返回摘要视图 (META_ABS)，转 B1 内置公开 CDN 探测"
        )
        pr = make_probe(
            probe_id="els_api_1", channel="publisher", method="publisher_api", outcome="unknown",
            facts={}, request_url=req_url, final_url=resp.url, http_status=200, evidence=[meta_ev], detail=detail,
        )
        return {"status": "failed", "reason": "not_entitled", "pii": pii, "canonical_url": parsed["canonical_url"],
                "xml_http_200": True, "probes": [pr], "references": [], "files": []}

    probes: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for idx, obj in enumerate(parsed["mmc_objects"], 1):
        eid, fname, cdn_url = obj["eid"], obj["filename"], obj.get("cdn_url", "")
        pid, rid = f"els_obj_{idx}", f"els_ref_{idx}"
        downloaded = None
        used_cdn = False
        final_u, ctype, cdisp = "", "", None
        if eid:
            obj_url = f"{ELSEVIER_API}/object/eid/{quote(eid, safe='')}"
            try:
                r = session.get(obj_url, headers=_elsevier_headers(api_key, insttoken, "*/*"), timeout=(8, 35))
                if r.status_code == 200 and r.content:
                    ctype = r.headers.get("content-type", "application/octet-stream")
                    cdisp = r.headers.get("content-disposition")
                    downloaded = _validate_and_store_file(r.content, fname, ctype, body_sha, objects_dir)
                    final_u = r.url
            except Exception:
                pass
        if not downloaded and cdn_url and pii:
            try:
                r = session.get(cdn_url, timeout=(8, 35), allow_redirects=True)
                if r.status_code == 200 and r.content:
                    ctype = r.headers.get("content-type", "application/octet-stream")
                    cdisp = r.headers.get("content-disposition")
                    downloaded = _validate_and_store_file(r.content, fname, ctype, body_sha, objects_dir)
                    final_u, used_cdn = r.url, True
            except Exception:
                pass

        if downloaded:
            if used_cdn and pii:
                ev_list = _store_cdn_pair(
                    evidence_dir, doi=doi, pii=pii, req_url=cdn_url, final_url=final_u,
                    content_type=ctype, content_disposition=cdisp, file_sha=downloaded["sha256"],
                )
                probes.append(make_probe(
                    probe_id=pid, channel="publisher", method="publisher_cdn", outcome="found",
                    facts={"matched": matched, "locator": public_https_url(cdn_url), "label": obj["label"]},
                    request_url=cdn_url, final_url=final_u, http_status=200, evidence=ev_list,
                ))
            else:
                probes.append(make_probe(
                    probe_id=pid, channel="publisher", method="publisher_api", outcome="found",
                    facts={"matched": matched, "locator": public_https_url(cdn_url) or downloaded["name"], "label": obj["label"]},
                    request_url=f"{ELSEVIER_API}/object/eid/{quote(eid, safe='')}",
                    final_url=final_u, http_status=200, evidence=[meta_ev],
                ))
            ref_u = public_https_url(cdn_url or final_u)
            ref_item: dict[str, Any] = {"id": rid, "channel": "publisher", "name": downloaded["name"],
                                        "label": obj["label"], "probe_ids": [pid]}
            if ref_u:
                ref_item["url"] = ref_u
            if parsed["canonical_url"]:
                ref_item["page"] = parsed["canonical_url"]
            references.append(ref_item)
            files.append({"sha256": downloaded["sha256"], "bytes": downloaded["bytes"],
                          "name": downloaded["name"], "probe_ids": [pid], "bindings": [{"ref_id": rid}]})

    if files:
        return {"status": "rescued", "reason": "ok", "pii": pii, "canonical_url": parsed["canonical_url"],
                "xml_http_200": True, "probes": probes, "references": references, "files": files}
    return {"status": "failed", "reason": "not_entitled", "pii": pii, "canonical_url": parsed["canonical_url"],
            "xml_http_200": True, "probes": [make_probe(
                probe_id="els_api_1", channel="publisher", method="publisher_api", outcome="unknown",
                facts={}, request_url=req_url, final_url=resp.url, http_status=200, evidence=[meta_ev],
                detail="Elsevier XML 检测到 mmc 但对象下载未成功，转 B1 内置公开 CDN",
            )], "references": references, "files": []}


def probe_elsevier_cdn(
    session: requests.Session,
    entry: dict[str, Any],
    objects_dir: Path,
    evidence_dir: Path,
    *,
    api_key: str = "",
    insttoken: str = "",
    max_mmc: int = 4,
) -> dict[str, Any]:
    """Probe `ars.els-cdn.com` for `mmc1..max_mmc` with verified DOI->PII mapping.

    Strict handoff-v1: HTTP 200 yields 2-artifact `publisher_cdn` `found`; HTTP 404 yields `unknown` (never `miss`).
    """
    doi = norm_doi(entry.get("doi"))
    body_sha = entry.get("pdf_sha256", "")
    pii = normalize_pii(entry.get("elsevier_pii")) or _fetch_pii_meta(session, doi, api_key, insttoken)
    if not pii and doi.startswith("10.1016/s"):
        pii = normalize_pii(doi.split("/", 1)[1])
    if not pii:
        pr = make_probe(
            probe_id="els_cdn_0", channel="publisher", method="publisher_cdn", outcome="unknown",
            facts={}, detail="缺少已验证的 Elsevier PII，无法构造可复核的 CDN 归属证据",
        )
        return {"status": "failed", "reason": "cdn_miss", "probes": [pr], "references": [], "files": []}

    matched: dict[str, str] = {"doi": doi}
    if entry.get("title"):
        matched["title"] = entry["title"]
    probes: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    miss_streak = 0

    for n in range(1, max_mmc + 1):
        hit_n = False
        for ext in CDN_EXTS:
            fname = f"mmc{n}.{ext}"
            cdn_url = f"https://ars.els-cdn.com/content/image/1-s2.0-{pii}-{fname}"
            try:
                r = session.get(cdn_url, timeout=(8, 30), allow_redirects=True)
            except Exception:
                continue
            if r.status_code != 200 or not r.content:
                continue
            ctype = r.headers.get("content-type", "application/octet-stream")
            cdisp = r.headers.get("content-disposition")
            dl = _validate_and_store_file(r.content, fname, ctype, body_sha, objects_dir)
            if not dl:
                continue
            pid, rid = f"els_cdn_{n}", f"els_cdn_ref_{n}"
            evs = _store_cdn_pair(
                evidence_dir, doi=doi, pii=pii, req_url=cdn_url, final_url=r.url,
                content_type=ctype, content_disposition=cdisp, file_sha=dl["sha256"],
            )
            probes.append(make_probe(
                probe_id=pid, channel="publisher", method="publisher_cdn", outcome="found",
                facts={"matched": matched, "locator": cdn_url, "label": f"Elsevier Supplementary ({fname})"},
                request_url=cdn_url, final_url=r.url, http_status=200, evidence=evs,
            ))
            references.append({
                "id": rid, "channel": "publisher", "name": dl["name"],
                "page": f"https://www.sciencedirect.com/science/article/pii/{pii}",
                "url": cdn_url, "probe_ids": [pid],
            })
            files.append({"sha256": dl["sha256"], "bytes": dl["bytes"], "name": dl["name"],
                          "probe_ids": [pid], "bindings": [{"ref_id": rid}]})
            hit_n = True
            break
        if hit_n:
            miss_streak = 0
        else:
            miss_streak += 1
            if n == 1 or miss_streak >= 2:
                break

    if files:
        return {"status": "rescued", "reason": "ok", "pii": pii, "probes": probes, "references": references, "files": files}
    pr = make_probe(
        probe_id="els_cdn_1", channel="publisher", method="publisher_cdn", outcome="unknown",
        facts={}, request_url=f"https://ars.els-cdn.com/content/image/1-s2.0-{pii}-mmc1.pdf",
        http_status=404, detail="Elsevier CDN mmc1 探测返回 404（记 unknown，不判无附件）",
    )
    return {"status": "failed", "reason": "cdn_miss", "pii": pii, "probes": [pr], "references": [], "files": []}


def _today_inst_usage(state_dir: Path) -> tuple[int, Counter[str]]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    total = 0
    by_pub: Counter[str] = Counter()
    for row in read_jsonl(state_dir / "supp_rescued.jsonl"):
        if str(row.get("at", "")).startswith(today) and str(row.get("bucket", "")) in ("B1", "B2", "B3"):
            total += 1
            by_pub[str(row.get("publisher") or "Other")] += 1
    return total, by_pub


def _record_result(state_dir: Path, entry: dict[str, Any], bucket: str, res: dict[str, Any], *, source: str = "") -> None:
    uid = entry["uid"]
    files, probes, refs = res.get("files") or [], res.get("probes") or [], res.get("references") or []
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
    if res.get("pii") or res.get("canonical_url"):
        master = load_master(state_dir)
        for e in master.get("entries", []):
            if e.get("uid") == uid:
                if res.get("pii"):
                    e["elsevier_pii"] = res["pii"]
                if res.get("canonical_url") and not e.get("publisher_url"):
                    e["publisher_url"] = res["canonical_url"]
                break
        save_master(state_dir, master)


def run_elsevier_b1(
    work_dir: Path,
    session: requests.Session,
    *,
    api_key: str,
    insttoken: str = "",
    delay_min: float = 4.0,
    delay_max: float = 8.0,
    breather_every: int = 30,
    breather_sec: int = 150,
    preflight_fail_limit: int = 3,
    cdn_fallback: bool = True,
    cdn_delay: float = 0.8,
    triage_filter: str = "default",
    do_route: bool = True,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    """Run B1 Elsevier Retrieval API serially with breather, preflight breaker & built-in CDN 2nd hop."""
    state_dir = work_dir / "_state"
    objects_dir, evidence_dir = work_dir / "_staging" / "objects", work_dir / "_staging" / "evidence"
    queue = next_queue(state_dir, "B1", triage_filter=triage_filter)

    counts: Counter[str] = Counter()
    cdn_counts: Counter[str] = Counter()
    cdn_cands: list[dict[str, Any]] = []
    early_hard_fails, xml_200_seen, preflight_tripped, files_saved = 0, 0, False, 0
    processed = 0
    for idx, entry in enumerate(queue):
        if idx > 0:
            if breather_every > 0 and breather_sec > 0 and processed % breather_every == 0:
                sleep_fn(breather_sec)
            elif delay_max > 0:
                sleep_fn(random.uniform(delay_min, max(delay_min, delay_max)))
        res = fetch_elsevier_api_supplements(session, entry, api_key, insttoken, objects_dir, evidence_dir)
        _record_result(state_dir, entry, "B1", res, source="elsevier_api")
        processed += 1
        counts[f"{res['status']}:{res.get('reason', '')}"] += 1
        files_saved += len(res.get("files") or [])
        if res["status"] == "failed" and res.get("reason") in ("not_entitled", "api_failed"):
            upd = dict(entry)
            if res.get("pii"):
                upd["elsevier_pii"] = res["pii"]
            cdn_cands.append(upd)
        if res["status"] == "rescued" or res.get("xml_http_200"):
            xml_200_seen += 1
            early_hard_fails = 0
        elif xml_200_seen == 0:
            early_hard_fails += 1
            if preflight_fail_limit and early_hard_fails >= preflight_fail_limit:
                preflight_tripped = True
                break

    if cdn_fallback and not preflight_tripped:
        for c_idx, entry in enumerate(cdn_cands):
            if c_idx > 0 and cdn_delay > 0:
                sleep_fn(cdn_delay)
            cres = probe_elsevier_cdn(session, entry, objects_dir, evidence_dir, api_key=api_key, insttoken=insttoken)
            _record_result(state_dir, entry, "B1", cres, source="elsevier_cdn")
            cdn_counts[f"{cres['status']}:{cres.get('reason', '')}"] += 1
            files_saved += len(cres.get("files") or [])

    routed = route_failures(state_dir, "B1") if (do_route and not preflight_tripped) else {}
    return {
        "bucket": "B1", "pending": len(queue), "processed": processed,
        "files_saved": files_saved, "preflight_tripped": preflight_tripped,
        "counts": dict(counts), "cdn_fallback_counts": dict(cdn_counts), "routed": routed,
    }


def run_elsevier_cdn(
    work_dir: Path, session: requests.Session, *, api_key: str = "", insttoken: str = "",
    delay: float = 0.8, triage_filter: str = "default", do_route: bool = True, sleep_fn=time.sleep,
) -> dict[str, Any]:
    """Run standalone public Elsevier CDN probe on current B1 queue (used in --mode cdn_only)."""
    state_dir = work_dir / "_state"
    objects_dir, evidence_dir = work_dir / "_staging" / "objects", work_dir / "_staging" / "evidence"
    queue = next_queue(state_dir, "B1", triage_filter=triage_filter)
    counts: Counter[str] = Counter()
    files_saved = 0
    for idx, entry in enumerate(queue):
        if idx > 0 and delay > 0:
            sleep_fn(delay)
        res = probe_elsevier_cdn(session, entry, objects_dir, evidence_dir, api_key=api_key, insttoken=insttoken)
        _record_result(state_dir, entry, "B1", res, source="elsevier_cdn")
        counts[f"{res['status']}:{res.get('reason', '')}"] += 1
        files_saved += len(res.get("files") or [])
    routed = route_failures(state_dir, "B1") if do_route else {}
    return {"bucket": "B1", "mode": "cdn_only", "processed": len(queue), "files_saved": files_saved,
            "counts": dict(counts), "routed": routed}
