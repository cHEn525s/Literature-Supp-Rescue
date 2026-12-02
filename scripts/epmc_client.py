"""Resilient Europe PMC REST client with retries, XML verification, and ZIP link discovery."""
from __future__ import annotations

import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import requests

from supp_common import norm_doi, utc_now

EPMC_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest/"
NCBI_IDCONV = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


def batch_ncbi_idconv(
    session: requests.Session, recs: list[dict[str, Any]], *, batch_size: int = 100, timeout: tuple[int, int] = (6, 10)
) -> dict[str, dict[str, str]]:
    """Fast 1-second batch lookup via NCBI PMC ID Converter (recovers PMCID & missing DOI)."""
    out: dict[str, dict[str, str]] = {}
    id_to_sids: dict[str, list[str]] = {}
    ids: list[str] = []
    for r in recs:
        sid = r["source_id"]
        p = str(r.get("pmid") or "").strip()
        d = norm_doi(r.get("doi"))
        key = p if p.isdigit() else d
        if not key:
            continue
        id_to_sids.setdefault(key.lower(), []).append(sid)
        if key not in ids:
            ids.append(key)

    for i in range(0, len(ids), batch_size):
        chunk = ids[i:i + batch_size]
        try:
            resp = session.get(
                NCBI_IDCONV,
                params={"ids": ",".join(chunk), "format": "json", "tool": "lit-supp-rescue", "email": "research@example.org"},
                timeout=timeout,
            )
            if resp.status_code != 200:
                continue
            for item in resp.json().get("records", []):
                pmcid = str(item.get("pmcid") or "").strip()
                doi_rec = norm_doi(item.get("doi"))
                pmid_rec = str(item.get("pmid") or "").strip()
                req_id = str(item.get("requested-id") or "").strip().lower()
                matched_sids = set(id_to_sids.get(req_id, []))
                if pmid_rec:
                    matched_sids.update(id_to_sids.get(pmid_rec.lower(), []))
                if doi_rec:
                    matched_sids.update(id_to_sids.get(doi_rec.lower(), []))
                for sid in matched_sids:
                    out[sid] = {"pmcid": pmcid, "doi": doi_rec, "pmid": pmid_rec}
        except Exception:
            continue
    return out


def _get_with_retry(
    session: requests.Session, url: str, *, timeout: int = 25, attempts: int = 3
) -> requests.Response:
    last_exc: Exception | None = None
    for i in range(attempts):
        try:
            resp = session.get(url, timeout=timeout)
            if resp.status_code not in RETRY_STATUS or i == attempts - 1:
                return resp
        except requests.RequestException as exc:
            last_exc = exc
            if i == attempts - 1:
                raise
        time.sleep(1.2 * (2 ** i))
    assert last_exc is not None
    raise last_exc


def _parse_xml_items(raw: bytes, doi: str, pmid: str, pmcid: str) -> list[dict[str, Any]]:
    if b"<!ENTITY" in raw.upper():
        raise ValueError("XML contains disallowed ENTITY")
    root = ET.fromstring(raw)
    local = lambda t: t.rsplit("}", 1)[-1]
    if local(root.tag) != "article":
        raise ValueError("Not an article XML")
    ids = {n.get("pub-id-type"): "".join(n.itertext()).strip()
           for n in root.iter() if local(n.tag) == "article-id"}
    xml_pmc = ids.get("pmcid") or ids.get("pmc") or ""
    if xml_pmc.removeprefix("PMC") != pmcid.removeprefix("PMC"):
        raise ValueError("PMCID mismatch")
    if pmid and ids.get("pmid") and str(pmid) != ids["pmid"]:
        raise ValueError("PMID mismatch")
    if doi and ids.get("doi") and norm_doi(doi) != norm_doi(ids["doi"]):
        raise ValueError("DOI mismatch")

    items: list[dict[str, Any]] = []
    pmc_page = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
    for node in root.iter():
        if local(node.tag) not in ("supplementary-material", "inline-supplementary-material"):
            continue
        label = " ".join("".join(node.itertext()).split())[:240]
        hrefs = list(dict.fromkeys(
            v for sub in node.iter() for k, v in sub.attrib.items() if local(k) == "href" and v
        ))
        for href in hrefs:
            name = Path(urllib.parse.unquote(urllib.parse.urlsplit(href).path).replace("\\", "/")).name
            if not name:
                continue
            items.append({
                "channel": "epmc", "name": name, "label": label or name, "href": href,
                "page": pmc_page, "url": pmc_page + "bin/" + urllib.parse.quote(name),
            })
    return items


def _post_with_retry(
    session: requests.Session, url: str, data: dict[str, Any], *, timeout: int = 15, attempts: int = 2
) -> requests.Response:
    last_exc: Exception | None = None
    for i in range(attempts):
        try:
            resp = session.post(url, data=data, timeout=timeout)
            if resp.status_code not in RETRY_STATUS or i == attempts - 1:
                return resp
        except requests.RequestException as exc:
            last_exc = exc
            if i == attempts - 1:
                raise
        time.sleep(1.0 * (2 ** i))
    assert last_exc is not None
    raise last_exc


def _row_to_epmc(
    session: requests.Session, row: dict[str, Any], doi: str, pmid: str, timeout: int
) -> dict[str, Any]:
    pmcid = str(row.get("pmcid") or "").strip()
    has_suppl = str(row.get("hasSuppl") or "").upper()
    doi_rec = norm_doi(row.get("doi"))
    pub_urls = [
        it["url"] for it in ((row.get("fullTextUrlList") or {}).get("fullTextUrl") or [])
        if isinstance(it, dict) and isinstance(it.get("url"), str)
        and str(it.get("site", "")).lower() in ("publisher", "doi")
        and str(it.get("documentStyle", "")).lower() == "html"
    ]
    if not re.fullmatch(r"PMC\d+", pmcid):
        if has_suppl == "Y":
            st, det = "found", "Europe PMC 元数据 hasSuppl=Y（无全文 XML）"
        elif has_suppl == "N":
            st, det = "miss", "Europe PMC 未标记补充材料"
        else:
            st, det = "unknown", f"Europe PMC 无全文 XML · hasSuppl={has_suppl or '未提供'}"
        return {"state": st, "detail": det, "pmcid": "", "has_suppl_flag": has_suppl,
                "items": [], "package_url": "", "publisher_urls": pub_urls, "doi_recovered": doi_rec, "checked_at": utc_now()}

    xml_url = f"{EPMC_BASE}{pmcid}/fullTextXML"
    try:
        xresp = _get_with_retry(session, xml_url, timeout=timeout, attempts=2)
        if xresp.status_code != 200:
            st = "found" if has_suppl == "Y" else ("miss" if has_suppl == "N" else "unknown")
            return {"state": st, "detail": f"Europe PMC XML HTTP {xresp.status_code} · hasSuppl={has_suppl or '未提供'}",
                    "pmcid": pmcid, "has_suppl_flag": has_suppl, "items": [], "package_url": "",
                    "publisher_urls": pub_urls, "doi_recovered": doi_rec, "checked_at": utc_now()}
        items = _parse_xml_items(xresp.content, doi or doi_rec, pmid, pmcid)
    except Exception as exc:
        st = "found" if has_suppl == "Y" else "unknown"
        return {"state": st, "detail": f"Europe PMC XML 解析异常 ({type(exc).__name__})",
                "pmcid": pmcid, "has_suppl_flag": has_suppl, "items": [], "package_url": "",
                "publisher_urls": pub_urls, "doi_recovered": doi_rec, "checked_at": utc_now()}

    pkg = f"{EPMC_BASE}{pmcid}/supplementaryFiles" if items else ""
    if items:
        st, det = "found", f"已核查全文 XML，检出附件 {len(items)} 条"
    elif has_suppl == "Y":
        st, det = "found", "Europe PMC hasSuppl=Y（XML 无独立 href）"
    else:
        st, det = "miss", "已核查 Europe PMC 全文 XML，未检出附件"
    return {"state": st, "detail": det, "pmcid": pmcid, "has_suppl_flag": has_suppl,
            "items": items, "package_url": pkg, "publisher_urls": pub_urls,
            "doi_recovered": doi_rec, "checked_at": utc_now()}


def batch_query_epmc(
    session: requests.Session, recs: list[dict[str, Any]], *, batch_size: int = 20, timeout: int = 10
) -> dict[str, dict[str, Any]]:
    """Run NCBI idconv first (fast), then Europe PMC GET batch with circuit-breaker."""
    ncbi_map = batch_ncbi_idconv(session, recs)
    results: dict[str, dict[str, Any]] = {}
    chunks = [recs[i:i + batch_size] for i in range(0, len(recs), batch_size)]
    epmc_tripped = False
    consec_fail = 0

    for chunk in chunks:
        clauses = []
        for r in chunk:
            d = norm_doi(r.get("doi")) or ncbi_map.get(r["source_id"], {}).get("doi", "")
            p = str(r.get("pmid") or "").strip()
            if p.isdigit():
                clauses.append(f"(EXT_ID:{p} AND SRC:MED)")
            elif d:
                clauses.append(f'DOI:"{d}"')
        by_pmid: dict[str, list[dict[str, Any]]] = {}
        by_doi: dict[str, list[dict[str, Any]]] = {}
        batch_err = "circuit_open" if epmc_tripped else ""

        if clauses and not epmc_tripped:
            try:
                resp = session.get(
                    EPMC_BASE + "search",
                    params={"query": " OR ".join(clauses), "format": "json", "resultType": "core", "pageSize": 100},
                    timeout=(5, timeout),
                )
                if resp.status_code == 200:
                    consec_fail = 0
                    for row in resp.json().get("resultList", {}).get("result", []):
                        rp = str(row.get("pmid") or row.get("id") or "").strip()
                        rd = norm_doi(row.get("doi"))
                        if rp.isdigit():
                            by_pmid.setdefault(rp, []).append(row)
                        if rd:
                            by_doi.setdefault(rd, []).append(row)
                else:
                    batch_err = f"HTTP {resp.status_code}"
                    consec_fail += 1
            except Exception as exc:
                batch_err = type(exc).__name__
                consec_fail += 1
            if consec_fail >= 2:
                epmc_tripped = True

        for r in chunk:
            sid = r["source_id"]
            nc = ncbi_map.get(sid, {})
            d = norm_doi(r.get("doi")) or nc.get("doi", "")
            p = str(r.get("pmid") or "").strip()
            nc_pmc = nc.get("pmcid", "")
            if not d and not p.isdigit():
                results[sid] = {"state": "unknown", "detail": "Europe PMC 缺少 DOI 或 PMID",
                                "pmcid": nc_pmc, "has_suppl_flag": "", "items": [], "package_url": "",
                                "publisher_urls": [], "doi_recovered": nc.get("doi", "")}
                continue
            if batch_err:
                det = (f"Europe PMC 熔断跳过 ({batch_err})；已由 NCBI 补得 {nc_pmc}"
                       if nc_pmc else f"Europe PMC 暂不可达 ({batch_err})，已熔断跳过")
                results[sid] = {"state": "unknown", "detail": det,
                                "pmcid": nc_pmc, "has_suppl_flag": "", "items": [], "package_url": "",
                                "publisher_urls": [], "doi_recovered": nc.get("doi", "")}
                continue
            cands = by_pmid.get(p, []) if p.isdigit() else by_doi.get(d, [])
            if not cands and d:
                cands = by_doi.get(d, [])
            cands = [row for row in cands
                     if (not d or not row.get("doi") or norm_doi(row.get("doi")) == d)
                     and (not p.isdigit() or not row.get("pmid") or str(row.get("pmid")) == p)]
            if len(cands) == 1:
                res = _row_to_epmc(session, cands[0], d, p, timeout)
                if nc_pmc and not res["pmcid"]:
                    res["pmcid"] = nc_pmc
                if nc.get("doi") and not res["doi_recovered"]:
                    res["doi_recovered"] = nc["doi"]
                results[sid] = res
            else:
                results[sid] = {"state": "unknown", "detail": "Europe PMC 未能唯一匹配文献",
                                "pmcid": nc_pmc, "has_suppl_flag": "", "items": [], "package_url": "",
                                "publisher_urls": [], "doi_recovered": nc.get("doi", "")}
        if not epmc_tripped:
            time.sleep(0.2)
    return results
