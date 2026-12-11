"""Resilient Europe PMC REST client with retries, XML verification, and ZIP link discovery."""
from __future__ import annotations

import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import requests

from body_clues import scan_xml_text
from supp_common import norm_doi, utc_now

EPMC_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest/"
NCBI_IDCONV = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
NCBI_EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
CROSSREF_WORKS = "https://api.crossref.org/works"
OPENALEX_WORKS = "https://api.openalex.org/works"
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


def batch_ncbi_idconv(
    session: requests.Session, recs: list[dict[str, Any]], *, batch_size: int = 100, timeout: tuple[int, int] = (6, 10)
) -> dict[str, dict[str, str]]:
    """Fast 1-second batch lookup via NCBI PMC ID Converter (recovers PMCID & missing DOI)."""
    out: dict[str, dict[str, str]] = {}
    id_to_sids: dict[str, list[str]] = {}
    ids: list[str] = []
    for r in recs:
        uid = r["uid"]
        p = str(r.get("pmid") or "").strip()
        d = norm_doi(r.get("doi"))
        key = p if p.isdigit() else d
        if not key:
            continue
        id_to_sids.setdefault(key.lower(), []).append(uid)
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


def fetch_ncbi_efetch_xml(session: requests.Session, pmcid: str, *, timeout: int = 12) -> bytes:
    """Fallback to NCBI EFetch PMC JATS XML when Europe PMC fullTextXML is unreachable."""
    if not re.fullmatch(r"PMC\d+", pmcid or ""):
        return b""
    try:
        r = _get_with_retry(
            session,
            f"{NCBI_EFETCH}?db=pmc&id={pmcid}&retmode=xml",
            timeout=timeout,
            attempts=2,
        )
        if r.status_code == 200 and r.content and b"<article" in r.content[:4000]:
            return r.content
    except Exception:
        return b""
    return b""


def _fetch_article_xml(session: requests.Session, pmcid: str, timeout: int, *, prefer_ncbi: bool = False) -> tuple[bytes, str]:
    if not prefer_ncbi:
        try:
            xresp = _get_with_retry(session, f"{EPMC_BASE}{pmcid}/fullTextXML", timeout=timeout, attempts=2)
            if xresp.status_code == 200 and xresp.content:
                return xresp.content, "epmc"
        except Exception:
            pass
    ncbi_raw = fetch_ncbi_efetch_xml(session, pmcid, timeout=timeout)
    if ncbi_raw:
        return ncbi_raw, "ncbi_efetch"
    return b"", ""


def _row_to_epmc(
    session: requests.Session, row: dict[str, Any], doi: str, pmid: str, timeout: int, *, need_xml_body: bool = False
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

    raw_xml, xml_src = _fetch_article_xml(session, pmcid, timeout)
    if not raw_xml:
        st = "found" if has_suppl == "Y" else ("miss" if has_suppl == "N" else "unknown")
        return {"state": st, "detail": f"PMC 全文 XML 暂不可达 · hasSuppl={has_suppl or '未提供'}",
                "pmcid": pmcid, "has_suppl_flag": has_suppl, "items": [], "package_url": "",
                "publisher_urls": pub_urls, "doi_recovered": doi_rec, "checked_at": utc_now()}
    try:
        items = _parse_xml_items(raw_xml, doi or doi_rec, pmid, pmcid)
    except Exception as exc:
        st = "found" if has_suppl == "Y" else "unknown"
        return {"state": st, "detail": f"PMC XML 解析异常 ({type(exc).__name__})",
                "pmcid": pmcid, "has_suppl_flag": has_suppl, "items": [], "package_url": "",
                "publisher_urls": pub_urls, "doi_recovered": doi_rec, "checked_at": utc_now()}

    pkg = f"{EPMC_BASE}{pmcid}/supplementaryFiles" if items else ""
    src_lbl = "NCBI EFetch XML" if xml_src == "ncbi_efetch" else "Europe PMC 全文 XML"
    if items:
        st, det = "found", f"已核查 {src_lbl}，检出附件 {len(items)} 条"
    elif has_suppl == "Y":
        st, det = "found", f"{src_lbl} 无独立 href，但 hasSuppl=Y"
    else:
        st, det = "miss", f"已核查 {src_lbl}，未检出附件标签"
    out = {"state": st, "detail": det, "pmcid": pmcid, "has_suppl_flag": has_suppl,
           "items": items, "package_url": pkg, "publisher_urls": pub_urls,
           "doi_recovered": doi_rec, "xml_source": xml_src, "checked_at": utc_now()}
    if need_xml_body:
        out["xml_body_scan"] = scan_xml_text(raw_xml)
    return out


def batch_query_epmc(
    session: requests.Session,
    recs: list[dict[str, Any]],
    *,
    batch_size: int = 20,
    timeout: int = 10,
    xml_body_uids: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Run NCBI idconv first, Europe PMC GET batch with circuit-breaker, and NCBI EFetch XML fallback."""
    ncbi_map = batch_ncbi_idconv(session, recs)
    want_body = xml_body_uids if xml_body_uids is not None else set()
    results: dict[str, dict[str, Any]] = {}
    chunks = [recs[i:i + batch_size] for i in range(0, len(recs), batch_size)]
    epmc_tripped = False
    consec_fail = 0

    for chunk in chunks:
        clauses = []
        for r in chunk:
            d = norm_doi(r.get("doi")) or ncbi_map.get(r["uid"], {}).get("doi", "")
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
            uid = r["uid"]
            nc = ncbi_map.get(uid, {})
            d = norm_doi(r.get("doi")) or nc.get("doi", "")
            p = str(r.get("pmid") or "").strip()
            nc_pmc = nc.get("pmcid", "") or str(r.get("pmcid") or "").strip()
            need_body = uid in want_body
            if not d and not p.isdigit() and not nc_pmc:
                results[uid] = {"state": "unknown", "detail": "Europe PMC 缺少 DOI 或 PMID",
                                "pmcid": "", "has_suppl_flag": "", "items": [], "package_url": "",
                                "publisher_urls": [], "doi_recovered": nc.get("doi", "")}
                continue
            if batch_err:
                if re.fullmatch(r"PMC\d+", nc_pmc):
                    raw_xml = fetch_ncbi_efetch_xml(session, nc_pmc, timeout=timeout)
                    if raw_xml:
                        try:
                            items = _parse_xml_items(raw_xml, d, p, nc_pmc)
                            st = "found" if items else "miss"
                            det = (f"EPMC 熔断，已由 NCBI EFetch XML 检出附件 {len(items)} 条"
                                   if items else "EPMC 熔断，已由 NCBI EFetch XML 核查，未检出附件标签")
                            res = {"state": st, "detail": det, "pmcid": nc_pmc, "has_suppl_flag": "",
                                   "items": items, "package_url": f"{EPMC_BASE}{nc_pmc}/supplementaryFiles" if items else "",
                                   "publisher_urls": [], "doi_recovered": nc.get("doi", ""), "xml_source": "ncbi_efetch"}
                            if need_body:
                                res["xml_body_scan"] = scan_xml_text(raw_xml)
                            results[uid] = res
                            continue
                        except Exception:
                            pass
                det = (f"Europe PMC 熔断跳过 ({batch_err})；已由 NCBI 补得 {nc_pmc}"
                       if nc_pmc else f"Europe PMC 暂不可达 ({batch_err})，已熔断跳过")
                results[uid] = {"state": "unknown", "detail": det,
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
                res = _row_to_epmc(session, cands[0], d, p, timeout, need_xml_body=need_body)
                if nc_pmc and not res["pmcid"]:
                    res["pmcid"] = nc_pmc
                if nc.get("doi") and not res["doi_recovered"]:
                    res["doi_recovered"] = nc["doi"]
                results[uid] = res
            else:
                results[uid] = {"state": "unknown", "detail": "Europe PMC 未能唯一匹配文献",
                                "pmcid": nc_pmc, "has_suppl_flag": "", "items": [], "package_url": "",
                                "publisher_urls": [], "doi_recovered": nc.get("doi", "")}
        if not epmc_tripped:
            time.sleep(0.2)
    return results


def _title_overlap(a: str, b: str) -> float:
    ta = set(re.findall(r"[a-z0-9]{3,}", (a or "").lower()))
    tb = set(re.findall(r"[a-z0-9]{3,}", (b or "").lower()))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta), len(tb))


def _year_close(y1: Any, y2: Any) -> bool:
    s1 = re.search(r"(?:19|20)\d{2}", str(y1 or ""))
    s2 = re.search(r"(?:19|20)\d{2}", str(y2 or ""))
    if not s1 or not s2:
        return True
    return abs(int(s1.group(0)) - int(s2.group(0))) <= 1


def recover_doi_by_title(
    session: requests.Session, title: str, year: Any = "", *, contact_email: str = "research@example.org", timeout: int = 10
) -> tuple[str, str]:
    """Recover high-confidence DOI (title token overlap >= 0.85, |year diff| <= 1): Crossref -> EuropePMC -> OpenAlex."""
    q = " ".join((title or "").split())
    if len(q) < 12:
        return "", ""
    # 1) Crossref
    try:
        r = session.get(CROSSREF_WORKS, params={"query.title": q, "rows": 3, "mailto": contact_email}, timeout=(5, timeout))
        if r.status_code == 200:
            for it in (r.json().get("message") or {}).get("items") or []:
                ct = " ".join(it.get("title") or [])
                parts = ((it.get("published") or it.get("issued") or {}).get("date-parts") or [[]])[0]
                cy = parts[0] if parts else ""
                cd = norm_doi(it.get("DOI"))
                if cd and _title_overlap(q, ct) >= 0.85 and _year_close(year, cy):
                    return cd, "crossref"
    except Exception:
        pass
    # 2) Europe PMC
    try:
        safe_q = q.replace('"', " ")
        r = session.get(EPMC_BASE + "search", params={"query": f'TITLE:"{safe_q}"', "format": "json", "pageSize": 3}, timeout=(5, timeout))
        if r.status_code == 200:
            for row in (r.json().get("resultList") or {}).get("result") or []:
                cd = norm_doi(row.get("doi"))
                if cd and _title_overlap(q, row.get("title", "")) >= 0.85 and _year_close(year, row.get("pubYear", "")):
                    return cd, "epmc"
    except Exception:
        pass
    # 3) OpenAlex
    try:
        r = session.get(OPENALEX_WORKS, params={"search": q, "per-page": 3, "mailto": contact_email}, timeout=(5, timeout))
        if r.status_code == 200:
            for w in r.json().get("results") or []:
                cd = norm_doi(w.get("doi"))
                if cd and _title_overlap(q, w.get("title") or w.get("display_name") or "") >= 0.85 and _year_close(year, w.get("publication_year", "")):
                    return cd, "openalex"
    except Exception:
        pass
    return "", ""


def _extract_relation_urls(relation: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for rel_key in ("is-supplemented-by", "has-part"):
        for item in relation.get(rel_key) or []:
            if not isinstance(item, dict):
                continue
            rid = str(item.get("id") or "").strip()
            rtype = str(item.get("id-type") or "").lower()
            if not rid:
                continue
            u = f"https://doi.org/{norm_doi(rid)}" if (rtype == "doi" and norm_doi(rid)) else (rid if rid.startswith(("http://", "https://")) else "")
            if u and u not in urls:
                urls.append(u)
    return urls


def query_crossref_relations(
    session: requests.Session, dois: list[str], *, contact_email: str = "research@example.org", timeout: int = 8
) -> dict[str, dict[str, Any]]:
    """Lightweight Crossref lookup for supplementary relations and publication type with circuit-breaker."""
    out: dict[str, dict[str, Any]] = {}
    consec_err = 0
    for raw in dict.fromkeys(norm_doi(d) for d in dois if norm_doi(d)):
        if consec_err >= 3:
            break
        try:
            r = session.get(
                f"{CROSSREF_WORKS}/{urllib.parse.quote(raw, safe='')}",
                params={"mailto": contact_email},
                timeout=(4, timeout),
            )
            if r.status_code == 200:
                consec_err = 0
                msg = r.json().get("message") or {}
                out[raw] = {
                    "relation_urls": _extract_relation_urls(msg.get("relation") or {}),
                    "pub_type": str(msg.get("type") or "").strip(),
                }
            elif r.status_code == 404:
                consec_err = 0
            else:
                consec_err += 1
        except Exception:
            consec_err += 1
        time.sleep(0.08)
    return out
