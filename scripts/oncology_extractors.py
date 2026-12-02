"""Oncology publisher-specific supplement extractors & strict handoff-v1 negative checks.

Extends `vendor/jsd/supp_finder.py` for clinical oncology RCT journals:
ASCO/JCO, NEJM, JAMA, LWW, OUP (Ann Oncol / The Oncologist), AACR, Wiley, TandF.
Captures BOTH Protocol/SAP and Supplementary Appendix/Data Supplement while blocking
main-article PDFs, COI disclosures, visual abstracts, and unrelated site links.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from supp_common import classify_publisher, norm_doi

JSD_DIR = Path(__file__).resolve().parent.parent / "vendor" / "jsd"
if str(JSD_DIR) not in sys.path:
    sys.path.insert(0, str(JSD_DIR))

from repository_resolver import expand_repository_candidates  # noqa: E402
from supp_finder import Candidate, find_all_candidates  # noqa: E402

_MAIN_ARTICLE_URL_RE = re.compile(
    r"(?i)(?:/content/pdf/10\.|/article-pdf/|/doi/(?:e?pdf|pdfdirect|full|abs)/|/pdfft\b|"
    r"/subjects/|/topics?/|/keywords?/|/search\?|/action/downloadcitation|/citation/download|"
    r"visual[-_]?abstract|author[-_]?audio|cme\.jamanetwork|podcasts?/)"
)
_COI_DISCLOSURE_RE = re.compile(
    r"(?i)(?:disclosures?\.pdf|icmje|conflict[-_\s]?of[-_\s]?interest|coi[-_]?form|author[-_]?disclosures?)"
)
_SUPP_SECTION_ID_RE = re.compile(
    r"(?i)(?:supplement|supporting|appendix|additional[-_\s]?file|data[-_\s]?supplement|online[-_\s]?content|esm)"
)
_EXPLICIT_NONE_RE = re.compile(
    r"(?i)(?:\bnone\.?\b|\bnot\s+applicable\b|\bno\s+(?:supplementary|supplemental|supporting)\s+"
    r"(?:material|materials|data|files?|information|appendix|appendices|tables?|figures?)\b|"
    r"\bno\s+additional\s+files?\b|\bthere\s+(?:are|is)\s+no\s+(?:supplementary|supplemental|supporting)\b)"
)


def direct_supplement_urls(doi: str, publisher: str = "", body_urls: list[str] | None = None) -> list[str]:
    """Return high-value direct supplement page URLs to try alongside landing page."""
    d = norm_doi(doi)
    pub = publisher or classify_publisher(d)
    urls: list[str] = []
    for u in (body_urls or []):
        s = str(u or "").strip()
        if s and s not in urls:
            urls.append(s)
    if pub == "ASCO" and d:
        u = f"https://ascopubs.org/doi/suppl/{d}"
        if u not in urls:
            urls.append(u)
    return urls


def is_oncology_false_positive(cand: Candidate, doi: str = "") -> bool:
    """Reject main article PDFs, COI disclosure forms, visual abstracts, and nav links."""
    u = str(cand.url or "").strip()
    label = f"{cand.filename or ''} {cand.link_text or ''}".strip()
    if not u or u.startswith("#") or u.lower().startswith("javascript:"):
        return True
    if _MAIN_ARTICLE_URL_RE.search(u):
        return True
    if _COI_DISCLOSURE_RE.search(u) or _COI_DISCLOSURE_RE.search(label):
        return True
    d = norm_doi(doi)
    if d:
        suffix = d.split("/", 1)[-1].lower()
        low_u = u.lower()
        if suffix and f"{suffix}.pdf" in low_u and not any(
            k in low_u for k in ("moesm", "suppl", "appendix", "protocol", "mmc", "ds_", "supplement")
        ):
            return True
    return False


def _cand(url: str, label: str, section: str, rule: str, base_url: str) -> Candidate:
    full = urljoin(base_url, url.strip())
    fname = Path(urlsplit(full).path).name or "supplement.bin"
    return Candidate(url=full, filename=fname, link_text=" ".join(label.split())[:200],
                     section=section, match_rule=rule, source_url=base_url)


def _extract_asco_jco(soup: BeautifulSoup, base_url: str, doi: str) -> list[Candidate]:
    out: list[Candidate] = []
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        txt = a.get_text(" ", strip=True)
        low = href.lower()
        if "/doi/suppl/" in low and ("suppl_file" in low or low.endswith((".pdf", ".xlsx", ".xls", ".docx", ".zip", ".csv"))):
            out.append(_cand(href, txt or Path(urlsplit(href).path).name, "asco_suppl", "asco_suppl_file", base_url))
        elif any(k in low for k in ("protocol_", "ds_", "redacted_protocol")) and low.endswith((".pdf", ".docx", ".xlsx", ".zip")):
            out.append(_cand(href, txt or "ASCO Supplement", "asco_suppl", "asco_named_file", base_url))
    return out


def _extract_nejm(soup: BeautifulSoup, base_url: str, doi: str) -> list[Candidate]:
    out: list[Candidate] = []
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        txt = a.get_text(" ", strip=True)
        low = href.lower()
        if "/doi/suppl/" in low and "suppl_file" in low:
            out.append(_cand(href, txt or Path(urlsplit(href).path).name, "nejm_suppl", "nejm_suppl_file", base_url))
        elif any(k in low for k in ("_protocol", "_appendix", "_data-sharing", "_sap")) and ".pdf" in low:
            out.append(_cand(href, txt or "NEJM Supplement", "nejm_suppl", "nejm_named_pdf", base_url))
    return out


def _extract_jama(soup: BeautifulSoup, base_url: str, doi: str) -> list[Candidate]:
    out: list[Candidate] = []
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        txt = a.get_text(" ", strip=True)
        low = href.lower()
        low_t = txt.lower()
        if "content_public" in low and any(k in low or k in low_t for k in ("supp", "protocol", "online", "appendix", "etable", "efigure")):
            out.append(_cand(href, txt or "JAMA Supplement", "jama_suppl", "jama_content_public", base_url))
        elif re.search(r"(?i)\b(?:supplement\s*[1-9]|trial\s+protocol|statistical\s+analysis\s+plan)\b", txt) and low.endswith((".pdf", ".docx", ".xlsx", ".zip")):
            out.append(_cand(href, txt, "jama_suppl", "jama_label_link", base_url))
    return out


def _extract_lww(soup: BeautifulSoup, base_url: str, doi: str) -> list[Candidate]:
    out: list[Candidate] = []
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        txt = a.get_text(" ", strip=True)
        low = href.lower()
        if "links.lww.com/" in low or ("lww.com" in low and any(k in low for k in ("sdc", "supp", "appendix"))):
            out.append(_cand(href, txt or "LWW Supplemental Digital Content", "lww_sdc", "lww_links", base_url))
    return out


def _extract_silverchair_oup_aacr(soup: BeautifulSoup, base_url: str, doi: str) -> list[Candidate]:
    out: list[Candidate] = []
    containers = soup.select(
        ".widget-ArticleDataSupplements, .widget-article-supplementary-data, "
        ".widget-SupplementaryData, .dataSuppLink, [data-component*='supplement'], #supplementary-data"
    )
    seen_tags = set()
    for box in containers:
        for a in box.find_all("a", href=True):
            seen_tags.add(id(a))
            href = str(a["href"]).strip()
            out.append(_cand(href, a.get_text(" ", strip=True) or "Supplementary Data", "silverchair_suppl", "silverchair_box", base_url))
    for tag in soup.find_all(["a", "iframe"]):
        if id(tag) in seen_tags:
            continue
        href = str(tag.get("href") or tag.get("src") or "").strip()
        low = href.lower()
        if any(k in low for k in ("/article-supplement/", "silverchair-cdn.com", "figshare.com", "10.6084/m9.figshare", "ars.els-cdn.com")):
            if "silverchair-cdn.com" in low and not any(k in low for k in ("supp", "mmc", "appendix", "protocol", "data", ".xlsx", ".zip", ".docx")):
                continue
            txt = tag.get_text(" ", strip=True) if tag.name == "a" else "Embedded Repository"
            out.append(_cand(href, txt or "Supplementary Material", "silverchair_suppl", "silverchair_link", base_url))
    return out


def _extract_wiley_tandf(soup: BeautifulSoup, base_url: str, doi: str) -> list[Candidate]:
    out: list[Candidate] = []
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        low = href.lower()
        txt = a.get_text(" ", strip=True)
        if "/action/downloadsupplement" in low or ("/doi/suppl/" in low and "suppl_file" in low) or "figshare.com" in low:
            out.append(_cand(href, txt or "Supporting Information", "wiley_tandf_suppl", "atypon_suppl", base_url))
    return out


_PUB_EXTRACTORS = {
    "ASCO": _extract_asco_jco,
    "NEJM": _extract_nejm,
    "JAMA": _extract_jama,
    "LWW": _extract_lww,
    "OUP": _extract_silverchair_oup_aacr,
    "AACR": _extract_silverchair_oup_aacr,
    "Wiley": _extract_wiley_tandf,
    "TandF": _extract_wiley_tandf,
}


def extract_oncology_candidates(
    html: str,
    page_url: str,
    *,
    doi: str = "",
    publisher: str = "",
    original_url: str = "",
    proxy: str = "",
    expand_repos: bool = True,
) -> list[Candidate]:
    """Combine oncology-specific DOM rules + vendor/jsd discovery, deduplicate & filter."""
    pub = publisher or classify_publisher(doi, page_url)
    soup = BeautifulSoup(html or "", "lxml")
    specialized: list[Candidate] = []
    fn = _PUB_EXTRACTORS.get(pub)
    if fn is not None:
        specialized.extend(fn(soup, page_url, doi))
    else:
        for ext in (_extract_silverchair_oup_aacr, _extract_wiley_tandf, _extract_lww):
            specialized.extend(ext(soup, page_url, doi))

    diag = find_all_candidates(html or "", page_url, original_url=original_url or page_url)
    merged: list[Candidate] = []
    seen: set[str] = set()
    for c in [*specialized, *(diag.candidates or [])]:
        u = str(c.url or "").strip()
        if not u or u in seen:
            continue
        if is_oncology_false_positive(c, doi):
            continue
        seen.add(u)
        merged.append(c)

    if expand_repos and merged:
        expanded = expand_repository_candidates(merged, proxy=proxy or None)
        merged = [c for c in expanded if not is_oncology_false_positive(c, doi)]
    return merged


def _jsonld_has_empty_supp(soup: BeautifulSoup, expected_doi: str) -> bool:
    exp = norm_doi(expected_doi)
    for sc in soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)}):
        try:
            data = json.loads(sc.string or sc.get_text() or "")
        except Exception:
            continue
        nodes = data if isinstance(data, list) else (data.get("@graph", [data]) if isinstance(data, dict) else [])
        for node in nodes:
            if not isinstance(node, dict):
                continue
            ntype = str(node.get("@type") or "")
            if not any(t in ntype for t in ("ScholarlyArticle", "MedicalScholarlyArticle")):
                continue
            ident = node.get("identifier") or node.get("sameAs") or node.get("@id") or ""
            if isinstance(ident, dict):
                ident = ident.get("value") or ""
            elif isinstance(ident, list):
                ident = " ".join(str(x) for x in ident)
            if exp and exp not in str(ident).lower():
                continue
            if "supplementaryMaterial" in node and node["supplementaryMaterial"] == []:
                return True
    return False


def detect_explicit_no_supp(html: str, expected_doi: str = "") -> tuple[str, str]:
    """Return (coverage, reason) ONLY when page strictly meets handoff-v1 HTML miss rules.

    Silent absence of a supplementary section returns ('', '') so caller reports `unknown`.
    """
    soup = BeautifulSoup(html or "", "lxml")
    if _jsonld_has_empty_supp(soup, expected_doi):
        return "complete_attachment_inventory", "jsonld_empty"
    for el in soup.find_all(["section", "div", "aside"]):
        marker = " ".join(filter(None, [
            str(el.get("id") or ""),
            " ".join(el.get("class") or []) if isinstance(el.get("class"), list) else str(el.get("class") or ""),
            str(el.get("data-component") or ""),
        ]))
        heading = el.find(["h1", "h2", "h3", "h4"])
        head_txt = heading.get_text(" ", strip=True) if heading else ""
        if not (_SUPP_SECTION_ID_RE.search(marker) or _SUPP_SECTION_ID_RE.search(head_txt)):
            continue
        if el.find("a", href=True):
            continue
        body_txt = " ".join(el.get_text(" ", strip=True).split())
        if len(body_txt) <= 400 and _EXPLICIT_NONE_RE.search(body_txt):
            return "explicit_none", "explicit_section_none"
    return "", ""
