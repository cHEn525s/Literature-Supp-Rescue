"""SA1 open PMC / Europe PMC supplementary fetcher with handoff-v1 evidence capture."""
from __future__ import annotations

import io
import tarfile
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import requests

from evidence_store import (
    inspect_zip_members,
    make_probe,
    sha256_bytes,
    store_artifact,
    store_json_evidence,
)
from supp_common import norm_doi

JSD_DIR = Path(__file__).resolve().parent.parent / "vendor" / "jsd"
import sys
if str(JSD_DIR) not in sys.path:
    sys.path.insert(0, str(JSD_DIR))
from supp_finder import validate_downloaded_file  # noqa: E402

NCBI_EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
PMC_S3_BASE = "https://pmc-oa-opendata.s3.amazonaws.com/"
EPMC_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest/"
MAX_PKG_BYTES = 120 * 1024 * 1024


def _identity_dict(entry: dict[str, Any]) -> dict[str, str]:
    ident: dict[str, str] = {}
    if entry.get("doi"):
        ident["doi"] = entry["doi"]
    if str(entry.get("pmid") or "").isdigit():
        ident["pmid"] = str(entry["pmid"])
    if entry.get("pmcid"):
        ident["pmcid"] = entry["pmcid"]
    if entry.get("title"):
        ident["title"] = entry["title"]
    return ident


def _parse_pmc_xml(raw: bytes, entry: dict[str, Any]) -> tuple[bool, list[dict[str, Any]], str]:
    """Verify JATS XML identity & extract supplementary-material refs; returns (complete, refs, err)."""
    if b"<!ENTITY" in raw.upper():
        return False, [], "xml_entity_rejected"
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return False, [], "xml_parse_error"
    local = lambda t: t.rsplit("}", 1)[-1]
    article = root if local(root.tag) == "article" else next((n for n in root.iter() if local(n.tag) == "article"), None)
    if article is None:
        return False, [], "no_article_node"
    txt_head = raw[:4000].decode("utf-8", errors="ignore").lower()
    if "does not allow downloading of the full text in xml" in txt_head:
        return False, [], "xml_redistribution_restricted"

    ids = {n.get("pub-id-type"): "".join(n.itertext()).strip()
           for n in article.iter() if local(n.tag) == "article-id"}
    pmcid = entry.get("pmcid", "")
    xml_pmc = ids.get("pmcid") or ids.get("pmc") or ""
    if pmcid and xml_pmc and xml_pmc.removeprefix("PMC") != pmcid.removeprefix("PMC"):
        return False, [], "pmcid_mismatch"
    if entry.get("doi") and ids.get("doi") and norm_doi(entry["doi"]) != norm_doi(ids["doi"]):
        return False, [], "doi_mismatch"

    refs: list[dict[str, Any]] = []
    pmc_page = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
    for node in article.iter():
        if local(node.tag) not in ("supplementary-material", "inline-supplementary-material"):
            continue
        label = " ".join("".join(node.itertext()).split())[:240]
        hrefs = list(dict.fromkeys(
            v for sub in node.iter() for k, v in sub.attrib.items() if local(k) == "href" and v
        ))
        for href in hrefs:
            name = Path(urllib.parse.unquote(urllib.parse.urlsplit(href).path).replace("\\", "/")).name
            if name:
                refs.append({
                    "name": name, "label": label or name, "page": pmc_page,
                    "url": pmc_page + "bin/" + urllib.parse.quote(name),
                })
    return True, refs, ""


def _validate_and_store(
    content: bytes, filename: str, body_sha: str, objects_dir: Path, headers: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    if not content:
        return None
    digest = sha256_bytes(content)
    if body_sha and digest == body_sha:
        return None  # Reject main article PDF masquerading as attachment
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / Path(filename).name
        tmp.write_bytes(content)
        ok, _ = validate_downloaded_file(str(tmp), content_bytes=content, headers=headers or {})
        if not ok:
            return None
    art = store_artifact(objects_dir, content, (headers or {}).get("content-type", "application/octet-stream"))
    return {"sha256": art["sha256"], "bytes": art["bytes"], "name": Path(filename).name}


def _fetch_from_pmc_s3(
    session: requests.Session, pmcid: str, ref_names: set[str], body_sha: str, objects_dir: Path
) -> tuple[list[dict[str, Any]], list[str]]:
    """Download supplements from NCBI's 2026 AWS S3 PMC Cloud bucket (`pmc-oa-opendata`)."""
    wanted = {n.casefold(): n for n in ref_names}
    keys: list[str] = []
    try:
        lr = session.get(PMC_S3_BASE, params={"list-type": "2", "prefix": f"{pmcid}."}, timeout=(6, 12))
        if lr.status_code == 200 and b"<Key>" in lr.content:
            root = ET.fromstring(lr.content)
            for node in root.iter():
                if node.tag.rsplit("}", 1)[-1] == "Key" and node.text:
                    k = node.text.strip()
                    if Path(k).name.casefold() in wanted:
                        keys.append(k)
    except Exception:
        pass
    if not keys:
        keys = [f"{pmcid}.1/{urllib.parse.quote(n)}" for n in ref_names]

    saved: list[dict[str, Any]] = []
    urls_used: list[str] = []
    seen_names: set[str] = set()
    for key in keys:
        base = Path(urllib.parse.unquote(key)).name
        if base.casefold() in seen_names:
            continue
        url = PMC_S3_BASE + key
        try:
            r = session.get(url, timeout=(6, 30))
            if r.status_code != 200 or not r.content:
                continue
            rec = _validate_and_store(r.content, base, body_sha, objects_dir, dict(r.headers))
            if rec:
                saved.append(rec)
                urls_used.append(url)
                seen_names.add(base.casefold())
        except Exception:
            continue
    return saved, urls_used


def fetch_pmc_supplements(
    session: requests.Session,
    entry: dict[str, Any],
    objects_dir: Path,
    evidence_dir: Path,
    epmc_circuit: dict[str, Any],
) -> dict[str, Any]:
    """Fetch supplements for an entry with PMCID via NCBI efetch XML + OA tgz / bin / EPMC ZIP."""
    pmcid = entry.get("pmcid", "")
    body_sha = entry.get("pdf_sha256", "")
    ident = _identity_dict(entry)
    probes: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []

    xml_url = ""
    xr = None
    if not epmc_circuit.get("tripped"):
        epmc_xml_url = f"{EPMC_BASE}{pmcid}/fullTextXML"
        try:
            er = session.get(epmc_xml_url, timeout=(5, 8))
            if er.status_code == 200 and b"<article" in er.content[:400]:
                xml_url, xr = epmc_xml_url, er
        except Exception:
            epmc_circuit["fails"] = epmc_circuit.get("fails", 0) + 1
            if epmc_circuit["fails"] >= 2:
                epmc_circuit["tripped"] = True
    if xr is None:
        xml_url = f"{NCBI_EFETCH}?db=pmc&id={pmcid}&retmode=xml"
        try:
            xr = session.get(xml_url, timeout=(6, 15))
        except Exception as exc:
            probes.append(make_probe(
                probe_id="epmc_xml_1", channel="epmc", method="epmc_xml", outcome="unknown",
                facts={}, request_url=xml_url, detail=f"PMC XML 获取异常: {type(exc).__name__}",
            ))
            return {"status": "failed", "reason": "epmc_unavailable", "probes": probes, "references": [], "files": []}

    if xr.status_code != 200:
        probes.append(make_probe(
            probe_id="epmc_xml_1", channel="epmc", method="epmc_xml", outcome="unknown",
            facts={}, request_url=xml_url, final_url=xr.url, http_status=xr.status_code,
            detail=f"NCBI efetch HTTP {xr.status_code}",
        ))
        return {"status": "failed", "reason": "epmc_unavailable", "probes": probes, "references": [], "files": []}

    complete, raw_refs, err = _parse_pmc_xml(xr.content, entry)
    if not complete:
        probes.append(make_probe(
            probe_id="epmc_xml_1", channel="epmc", method="epmc_xml", outcome="unknown",
            facts={}, request_url=xml_url, final_url=xr.url, http_status=xr.status_code,
            detail=f"PMC XML 不可用: {err}",
        ))
        return {"status": "failed", "reason": "epmc_unavailable", "probes": probes, "references": [], "files": []}

    xml_art = store_artifact(evidence_dir, xr.content, "application/xml")
    if not raw_refs:
        probes.append(make_probe(
            probe_id="epmc_xml_1", channel="epmc", method="epmc_xml", outcome="miss",
            facts={"matched": ident, "pmcid": pmcid, "metadata_probe_id": "epmc_xml_1",
                   "complete": True, "reference_count": 0},
            request_url=xml_url, final_url=xr.url, http_status=200, evidence=[xml_art],
        ))
        return {"status": "failed", "reason": "epmc_no_supp", "probes": probes, "references": [], "files": []}

    probes.append(make_probe(
        probe_id="epmc_xml_1", channel="epmc", method="epmc_xml", outcome="found",
        facts={"matched": ident, "locator": f"pmc_xml:{pmcid}", "label": f"PMC XML {len(raw_refs)} refs"},
        request_url=xml_url, final_url=xr.url, http_status=200, evidence=[xml_art],
    ))
    ref_by_name: dict[str, dict[str, Any]] = {}
    for idx, rf in enumerate(raw_refs, 1):
        rid = f"epmc_ref_{idx}"
        rec_ref = {"id": rid, "channel": "epmc", "name": rf["name"], "label": rf["label"],
                   "page": rf["page"], "url": rf["url"], "probe_ids": ["epmc_xml_1"]}
        references.append(rec_ref)
        ref_by_name[rf["name"].casefold()] = rec_ref

    # Route 1: AWS S3 PMC Cloud Service (pmc-oa-opendata, 2026 official NIH bucket, 0 anti-bot)
    s3_files, s3_urls = _fetch_from_pmc_s3(session, pmcid, {r["name"] for r in raw_refs}, body_sha, objects_dir)
    if s3_files:
        pkg_ev = store_json_evidence(evidence_dir, {"pmcid": pmcid, "s3_urls": s3_urls, "count": len(s3_files)})
        probes.append(make_probe(
            probe_id="epmc_pkg_1", channel="epmc", method="epmc_package", outcome="found",
            facts={"matched": ident, "locator": f"pmc_s3:{pmcid}", "label": f"PMC S3 Cloud ({len(s3_files)} files)"},
            request_url=s3_urls[0], final_url=s3_urls[0], http_status=200, evidence=[pkg_ev],
        ))
        for fobj in s3_files:
            ref = ref_by_name.get(fobj["name"].casefold())
            bindings = [{"ref_id": ref["id"]}] if ref else []
            files.append({**fobj, "probe_ids": ["epmc_pkg_1"], "bindings": bindings})

    # Route 2: Direct PMC /bin/<filename> (for non-OA-subset articles where oa.fcgi has no tgz)
    fulfilled = {b["ref_id"] for f in files for b in f["bindings"]}
    if len(fulfilled) < len(references):
        for ref in references:
            if ref["id"] in fulfilled:
                continue
            try:
                br = session.get(ref["url"], timeout=(6, 25), allow_redirects=True)
                if br.status_code == 200 and br.content:
                    rec = _validate_and_store(br.content, ref["name"], body_sha, objects_dir, dict(br.headers))
                    if rec:
                        pid = f"pmc_bin_{ref['id']}"
                        bev = store_json_evidence(evidence_dir, {"pmcid": pmcid, "url": ref["url"], "sha256": rec["sha256"]})
                        probes.append(make_probe(
                            probe_id=pid, channel="epmc", method="epmc_package", outcome="found",
                            facts={"matched": ident, "locator": f"pmc_bin:{ref['name']}", "label": ref["label"]},
                            request_url=ref["url"], final_url=br.url, http_status=200, evidence=[bev],
                        ))
                        files.append({**rec, "probe_ids": [pid], "bindings": [{"ref_id": ref["id"]}]})
                        fulfilled.add(ref["id"])
            except Exception:
                continue

    # Route 3: Europe PMC raw ZIP (kept raw with member bindings!) if circuit closed & still missing refs
    if len(fulfilled) < len(references) and not epmc_circuit.get("tripped"):
        zip_url = f"{EPMC_BASE}{pmcid}/supplementaryFiles"
        try:
            zr = session.get(zip_url, timeout=(5, 12))
            if zr.status_code == 200 and zr.content[:2] == b"PK":
                members = inspect_zip_members(zr.content)
                zart = store_artifact(objects_dir, zr.content, "application/zip")
                zev = store_json_evidence(evidence_dir, {"pmcid": pmcid, "zip_sha256": zart["sha256"], "members": len(members)})
                probes.append(make_probe(
                    probe_id="epmc_zip_1", channel="epmc", method="epmc_package", outcome="found",
                    facts={"matched": ident, "locator": f"epmc_zip:{pmcid}", "label": f"Europe PMC ZIP ({len(members)} members)"},
                    request_url=zip_url, final_url=zr.url, http_status=200, evidence=[zev],
                ))
                bindings = []
                for m in members:
                    ref = ref_by_name.get(m["basename"].casefold())
                    if ref:
                        bindings.append({"ref_id": ref["id"], "member": m["member"], "member_sha256": m["member_sha256"]})
                        fulfilled.add(ref["id"])
                files.append({"sha256": zart["sha256"], "bytes": zart["bytes"], "name": f"{pmcid}_supplements.zip",
                              "probe_ids": ["epmc_zip_1"], "bindings": bindings})
        except Exception:
            epmc_circuit["fails"] = epmc_circuit.get("fails", 0) + 1
            if epmc_circuit["fails"] >= 2:
                epmc_circuit["tripped"] = True

    if files and len(fulfilled) >= len(references):
        return {"status": "rescued", "reason": "ok", "probes": probes, "references": references, "files": files}
    if files:
        return {"status": "failed", "reason": "epmc_partial", "probes": probes, "references": references, "files": files}
    return {"status": "failed", "reason": "epmc_zip_failed", "probes": probes, "references": references, "files": []}
