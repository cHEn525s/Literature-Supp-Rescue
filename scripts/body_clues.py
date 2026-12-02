"""Enhanced oncology RCT body PDF clue & external supplement URL scanner."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

CLUE_RULES_VERSION = "ls-body-clue-v2-oncology"

# Exact Literature-Screen strict regex (preserved for compatibility)
LS_STRICT_CLUE = re.compile(
    r"(?i)\b(?:supplement(?:ary|al)?\s+(?:fig(?:ure)?s?\b|tables?\b|data\b|materials?\b|"
    r"information\b|appendix\b|files?\b)|supporting\s+(?:information|files?|data)\b|"
    r"additional\s+files?\b|(?:online|web|electronic)\s+(?:appendix|supplement)\b)"
)

# Oncology RCT high-recall, low-FP patterns (JCO, JAMA, Lancet, NEJM, LWW, Springer, Nature)
ONCOLOGY_ENHANCED_CLUE = re.compile(
    r"(?i)(?:"
    r"\bdata\s+supplements?\b|"
    r"\bonline[-\s]only\s+(?:material|appendix|supplement|table|figure|data)\b|"
    r"\be(?:table|figure|fig\.?|appendix|supplement|methods?)\s*[A-Z]?\d+\b|"
    r"\bsupplement\s*[1-9]\b|"
    r"\bwebappendix\b|"
    r"\bsee\s+online\s+for\s+(?:the\s+)?appendix\b|"
    r"\bappendix\s+(?:pp?\.?\s*\d+|(?:fig(?:ure)?\.?|table)s?\s*[A-Z]?\d+|"
    r"is\s+included\s+in\s+the\s+full[-\s]text|provides\s+(?:the\s+)?(?:full|further|additional|detailed))|"
    r"\bweb(?:table|figure|panel)\s*[A-Z]?\d*\b|"
    r"\bsupplemental\s+digital\s+content\b|"
    r"\bonline\s+resource\s*\d+\b|"
    r"\bextended\s+data\s+(?:fig(?:ure)?\.?|table)\s*\d+\b|"
    r"\b(?:table|fig(?:ure)?\.?)\s*S\d+[A-Za-z]?\b|"
    r"\b(?:available|found)\s+(?:online\s+)?at\s+NEJM\.org\b|"
    r"\b(?:study\s+)?protocol\s+(?:is\s+)?available\s+(?:online|with\s+the\s+full\s+text|at)\b"
    r")"
)

EXTERNAL_SUPP_URL = re.compile(
    r"https?://(?:links\.lww\.com/[^\s<>)\"']+|"
    r"(?:[\w-]+\.)?figshare\.com/[^\s<>)\"']+|"
    r"zenodo\.org/(?:record|records|doi)/[^\s<>)\"']+|"
    r"datadryad\.org/[^\s<>)\"']+|"
    r"osf\.io/[A-Za-z0-9]+[^\s<>)\"']*|"
    r"data\.mendeley\.com/datasets/[^\s<>)\"']+|"
    r"ascopubs\.org/doi/suppl/[^\s<>)\"']+|"
    r"(?:www\.)?nejm\.org/doi/suppl/[^\s<>)\"']+|"
    r"static-content\.springer\.com/esm/[^\s<>)\"']+|"
    r"ars\.els-cdn\.com/content/image/[^\s<>)\"']*mmc[^\s<>)\"']*)",
    re.I,
)


def compute_text_digest(pages: list[tuple[int, str]]) -> str:
    """Frozen handoff-v1 text_digest: sorted `<page>\\t<sha256(page_text)>\\n` UTF-8 SHA-256."""
    lines = [
        f"{pg}\t{hashlib.sha256(txt.encode('utf-8')).hexdigest()}\n"
        for pg, txt in sorted(pages, key=lambda x: x[0])
    ]
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


def _extract_pdf_link_uris(pdf_path: Path) -> list[str]:
    """Scan PDF annotation URIs separately from body text (never alters text_digest)."""
    if not pdf_path.is_file():
        return []
    import pymupdf

    urls: list[str] = []
    seen: set[str] = set()
    try:
        with pymupdf.open(str(pdf_path)) as doc:
            for pg in doc:
                for lnk in pg.get_links() or []:
                    uri = str(lnk.get("uri") or "").strip()
                    if uri and EXTERNAL_SUPP_URL.search(uri) and uri not in seen:
                        seen.add(uri)
                        urls.append(uri)
    except Exception:
        return []
    return urls


def _load_pages(pdf_path: Path, cache_dir: Path | None, sha: str) -> tuple[list[tuple[int, str]], bool]:
    if cache_dir and sha and cache_dir.is_dir():
        for cand in sorted(cache_dir.glob(f"{sha}*.json")):
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                pages = [(int(p.get("pdf_page", i + 1)), str(p.get("text", "")))
                         for i, p in enumerate(data.get("pages", []))]
                if pages:
                    return pages, bool(data.get("blocked", False))
            except Exception:
                pass
    if not pdf_path.is_file():
        return [], True
    import pymupdf

    pages: list[tuple[int, str]] = []
    non_empty = 0
    with pymupdf.open(str(pdf_path)) as doc:
        for i, pg in enumerate(doc, 1):
            txt = pg.get_text("text") or ""
            if len(txt.strip()) >= 80:
                non_empty += 1
            pages.append((i, txt))
    blocked = len(pages) == 0 or (non_empty / max(1, len(pages))) < 0.5
    return pages, blocked


def scan_body_pdf(pdf_path: Path, sha: str, cache_dir: Path | None = None) -> dict[str, Any]:
    """Scan body PDF (or LS text cache) for strict + oncology-enhanced clues and URLs."""
    pages, blocked = _load_pages(pdf_path, cache_dir, sha)
    link_uris = _extract_pdf_link_uris(pdf_path)
    if not pages:
        return {
            "body_channel": {"state": "unknown", "detail": "暂无可核查的匹配正文", "pdf_sha256": sha},
            "match_tier": "none", "clues": [], "body_urls": link_uris, "pdf_link_uris": link_uris,
            "page_count": 0, "probe_facts": {},
        }

    text_digest = compute_text_digest(pages)
    strict_hit: dict[str, Any] | None = None
    enh_hit: dict[str, Any] | None = None
    clues: list[str] = []
    urls: list[str] = []
    seen_urls: set[str] = set()

    for pg_no, text in pages:
        for um in EXTERNAL_SUPP_URL.finditer(text):
            u = um.group(0).rstrip(".,;)]}")
            if u not in seen_urls:
                seen_urls.add(u)
                urls.append(u)
        m_s = LS_STRICT_CLUE.search(text)
        if m_s:
            tok = m_s.group(0).strip()
            if tok not in clues and len(clues) < 8:
                clues.append(tok)
            if strict_hit is None:
                quote = text[max(0, m_s.start() - 30):m_s.end() + 50].strip()
                strict_hit = {"page": pg_no, "quote": quote, "locator": "page_text"}
        m_e = ONCOLOGY_ENHANCED_CLUE.search(text)
        if m_e:
            tok = m_e.group(0).strip()
            if tok not in clues and len(clues) < 8:
                clues.append(tok)
            if enh_hit is None:
                quote = text[max(0, m_e.start() - 30):m_e.end() + 50].strip()
                enh_hit = {"page": pg_no, "quote": quote, "locator": "page_text"}

    for u in link_uris:
        if u not in seen_urls:
            seen_urls.add(u)
            urls.append(u)

    hit = strict_hit or enh_hit
    if hit or urls:
        tier = "strict" if strict_hit else ("enhanced" if enh_hit else "url")
        detail = (f"第 {hit['page']} 页 · {hit['quote']}" if hit
                  else f"正文检出外部附件链接 {len(urls)} 条 · {urls[0]}")
        ch = {"state": "found", "detail": detail, "pdf_sha256": sha}
        if hit:
            ch["page"] = hit["page"]
        facts = {
            "pdf_sha256": sha,
            "page": int(hit["page"]) if hit else 1,
            "locator": hit["locator"] if hit else f"pdf_uri:{urls[0]}",
            "quote": hit["quote"] if hit else urls[0],
            "clue_rules_version": "ls-body-clue-v1" if tier == "strict" else CLUE_RULES_VERSION,
        }
        return {"body_channel": ch, "match_tier": tier, "clues": clues, "body_urls": urls,
                "pdf_link_uris": link_uris, "page_count": len(pages), "probe_facts": facts}

    if blocked:
        ch = {"state": "unknown", "detail": f"正文共 {len(pages)} 页，文字层不完整（疑似扫描件），留待核查", "pdf_sha256": sha}
        facts = {"pdf_sha256": sha, "page_count": len(pages), "blocked": True}
    else:
        ch = {"state": "miss", "detail": f"逐页核查 {len(pages)} 页（含肿瘤增强规则），未检出附件引用", "pdf_sha256": sha}
        facts = {
            "pdf_sha256": sha,
            "page_count": len(pages),
            "scanned_pages": len(pages),
            "text_digest": text_digest,
            "blocked": False,
            "clue_rules_version": CLUE_RULES_VERSION,
            "match_count": 0,
        }
    return {"body_channel": ch, "match_tier": "none", "clues": [], "body_urls": [],
            "pdf_link_uris": [], "page_count": len(pages), "probe_facts": facts}
