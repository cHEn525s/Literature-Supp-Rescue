"""Read-only generic bibliographic input reader (.bib / .xlsx / .csv / .tsv) and optional PDF matcher."""
from __future__ import annotations

import csv
import hashlib
import re
from pathlib import Path
from typing import Any

from supp_common import norm_doi, norm_title, safe_filename_part, split_bib_blocks

SUPPORTED_EXTS = frozenset({".bib", ".xlsx", ".csv", ".tsv"})
_PMID_URL_RE = re.compile(r"pubmed\.ncbi\.nlm\.nih\.gov/(\d{5,9})", re.I)
_PMCID_RE = re.compile(r"\b(PMC\d{5,9})\b", re.I)
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_NUM_PREFIX_RE = re.compile(r"^0*(\d{1,5})[-_\s]")
_DOI_IN_NAME_RE = re.compile(r"(10[._]\d{4,9}[._/-].+)$", re.I)
_SUPP_MARKER_HEADERS = frozenset({"附件状态", "补充材料状态", "附件数量", "附件文件名清单", "supp_status", "supp_files_count"})
_PRIOR_DONE_VALUES = frozenset({"已取得", "确认无附件", "ready", "rescued", "confirmed_no_supp"})

_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "number": ("序号", "no", "no.", "number", "#"),
    "cite_key": ("cite_key", "citekey", "bibtex_key", "key", "引用键"),
    "title": ("title", "原题名", "题名", "标题", "article title", "document title"),
    "author": ("author", "authors", "作者"),
    "journal": ("journal", "期刊", "source", "source title", "publication", "booktitle"),
    "year": ("year", "年份", "pub_year", "publication year", "publication date", "date"),
    "doi": ("doi", "di", "digital object identifier"),
    "pmid": ("pmid", "pubmed id", "pubmed_id", "pm"),
    "pmcid": ("pmcid", "pmc", "pmc id", "pmc_id"),
    "url": ("url", "publisher_url", "link", "article_url", "来源链接"),
    "pub_type": ("pub_type", "publication type", "document type", "doc_type", "文献类型", "type", "entry_type"),
    "pdf_path": ("pdf_path", "local_pdf", "正文路径", "pdf相对路径", "pdf 相对路径", "pdf 相对路径或未取得原因", "pdf"),
    "prev_status": ("附件状态", "补充材料状态", "supp_status", "状态", "status"),
}


def _norm_hdr(raw: Any) -> str:
    return re.sub(r"\s+", " ", str(raw or "").strip().lower())


def _map_headers(headers: list[Any]) -> tuple[dict[str, int], bool]:
    normed = [_norm_hdr(h) for h in headers]
    is_supp_table = any(h in _SUPP_MARKER_HEADERS for h in normed)
    col_map: dict[str, int] = {}
    for field, aliases in _HEADER_ALIASES.items():
        for alias in aliases:
            if alias in normed:
                col_map[field] = normed.index(alias)
                break
    return col_map, is_supp_table


def _parse_year(raw: Any) -> str:
    m = _YEAR_RE.search(str(raw or ""))
    return m.group(0) if m else ""


def _parse_pmid(raw: Any, url: str = "") -> str:
    s = re.sub(r"\D+", "", str(raw or "").split(".", 1)[0])
    if s:
        return s
    m = _PMID_URL_RE.search(url or "")
    return m.group(1) if m else ""


def _parse_pmcid(*parts: Any) -> str:
    blob = " ".join(str(x or "") for x in parts)
    m = _PMCID_RE.search(blob)
    return m.group(1).upper() if m else ""


def parse_bib_fields(raw_block: str) -> tuple[str, dict[str, str]]:
    """Parse BibTeX entry type and field values supporting nested braces."""
    tm = re.match(r"\s*@([a-zA-Z]+)\s*\{", raw_block)
    entry_type = tm.group(1).lower() if tm else "article"
    out: dict[str, str] = {}
    pos = raw_block.find(",")
    if pos < 0:
        return entry_type, out
    i, n = pos + 1, len(raw_block)
    while i < n:
        m = re.match(r"\s*([a-zA-Z_][a-zA-Z0-9_-]*)\s*=\s*", raw_block[i:])
        if not m:
            i += 1
            continue
        key, i = m.group(1).strip().lower(), i + m.end()
        if i >= n:
            break
        if raw_block[i] == "{":
            depth, start, i = 1, i + 1, i + 1
            while i < n and depth > 0:
                depth += 1 if raw_block[i] == "{" else (-1 if raw_block[i] == "}" else 0)
                i += 1
            val = raw_block[start:max(start, i - 1)]
        elif raw_block[i] == '"':
            start, i = i + 1, i + 1
            while i < n and not (raw_block[i] == '"' and raw_block[i - 1] != "\\"):
                i += 1
            val, i = raw_block[start:i], i + 1
        else:
            start = i
            while i < n and raw_block[i] not in ",}\r\n":
                i += 1
            val = raw_block[start:i]
        val = re.sub(r"\s+", " ", val.replace("{", "").replace("}", "")).strip()
        if key not in out or not out[key]:
            out[key] = val
    return entry_type, out


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_table_rows(path: Path) -> tuple[list[str], list[list[Any]]]:
    ext = path.suffix.lower()
    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.reader(fh, delimiter=delim))
        return ([str(c or "") for c in rows[0]] if rows else []), rows[1:]
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        ws = wb.active
        all_rows = [list(r) for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()
    while all_rows and not any(str(c or "").strip() for c in all_rows[0]):
        all_rows.pop(0)
    if not all_rows:
        return [], []
    headers = [str(c or "").strip() for c in all_rows[0]]
    body = [r for r in all_rows[1:] if any(str(c or "").strip() for c in r)]
    return headers, body


def _load_prior_map(xlsx_path: Path) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """Read companion supplement Excel for prior completed status / 3-digit row number."""
    by_doi: dict[str, dict[str, str]] = {}
    by_title: dict[str, dict[str, str]] = {}
    if not xlsx_path.is_file():
        return by_doi, by_title
    headers, rows = _load_table_rows(xlsx_path)
    col_map, is_supp = _map_headers(headers)
    def _cell(row: list[Any], key: str) -> str:
        idx = col_map.get(key)
        return str(row[idx] or "").strip() if idx is not None and idx < len(row) else ""
    for row in rows:
        info = {
            "number": _cell(row, "number"),
            "pdf_path": _cell(row, "pdf_path"),
            "prev_status": _cell(row, "prev_status") if is_supp else "",
        }
        d = norm_doi(_cell(row, "doi"))
        t = norm_title(_cell(row, "title"))
        if d:
            by_doi[d] = info
        if t:
            by_title[t] = info
    return by_doi, by_title


def _index_pdfs(pdf_dirs: list[tuple[str, Path]]) -> dict[str, dict[str, Path]]:
    idx: dict[str, dict[str, Path]] = {"by_doi_key": {}, "by_group_num": {}, "by_stem": {}}
    seen_dirs: set[str] = set()
    for grp, d in pdf_dirs:
        if not d.is_dir():
            continue
        dk = f"{grp}::{d.resolve()}"
        if dk in seen_dirs:
            continue
        seen_dirs.add(dk)
        for fp in sorted(d.rglob("*.pdf")):
            stem = fp.stem
            low_stem = stem.lower()
            idx["by_stem"].setdefault(low_stem, fp)
            stripped = _NUM_PREFIX_RE.sub("", low_stem)
            if stripped and stripped != low_stem:
                idx["by_stem"].setdefault(stripped, fp)
            nm = _NUM_PREFIX_RE.match(stem)
            if nm and grp:
                idx["by_group_num"].setdefault(f"{grp}::{int(nm.group(1))}", fp)
            dm = _DOI_IN_NAME_RE.search(stem)
            if dm:
                idx["by_doi_key"].setdefault(safe_filename_part(dm.group(1)).lower(), fp)
    return idx


def _match_pdf(rec: dict[str, Any], base_dir: Path, pdf_idx: dict[str, dict[str, Path]]) -> tuple[str, str]:
    raw_p = str(rec.get("raw_pdf_path") or "").strip()
    if raw_p and raw_p.lower().endswith(".pdf"):
        cand = Path(raw_p)
        if not cand.is_absolute():
            cand = base_dir / cand
        if cand.is_file():
            return str(cand.resolve()), _sha256_file(cand)
    doi = rec.get("doi") or ""
    if doi:
        dk = safe_filename_part(doi).lower()
        if dk in pdf_idx["by_doi_key"]:
            fp = pdf_idx["by_doi_key"][dk]
            return str(fp.resolve()), _sha256_file(fp)
    num = re.sub(r"\D+", "", str(rec.get("number") or ""))
    if num and rec.get("group"):
        gn = f"{rec['group']}::{int(num)}"
        if gn in pdf_idx["by_group_num"]:
            fp = pdf_idx["by_group_num"][gn]
            return str(fp.resolve()), _sha256_file(fp)
    ck = safe_filename_part(rec.get("cite_key") or "").lower()
    if ck and ck in pdf_idx["by_stem"]:
        fp = pdf_idx["by_stem"][ck]
        return str(fp.resolve()), _sha256_file(fp)
    return "", ""


def _find_companion_xlsx(bib_path: Path) -> Path | None:
    for name in ("补充材料下载情况.xlsx", "下载情况.xlsx"):
        cand = bib_path.parent / name
        if cand.is_file():
            return cand
    return None


def discover_inputs(inputs: list[str]) -> list[tuple[str, Path, Path | None]]:
    """Expand file/directory arguments into (group_name, source_path, companion_xlsx)."""
    items: list[tuple[str, Path, Path | None]] = []
    for raw in inputs:
        p = Path(raw).expanduser().resolve()
        if p.is_file():
            if p.suffix.lower() not in SUPPORTED_EXTS:
                raise ValueError(f"Unsupported input format: {p.name} (expected .bib/.xlsx/.csv/.tsv)")
            comp = _find_companion_xlsx(p) if p.suffix.lower() == ".bib" else None
            items.append((p.stem, p, comp))
            continue
        if not p.is_dir():
            raise FileNotFoundError(f"Input path not found: {p}")
        dirs = [p] + sorted(d for d in p.rglob("*") if d.is_dir() and not d.name.startswith("_") and d.name not in ("补充材料", "正文 PDF"))
        for d in dirs:
            grp = d.name
            bibs = sorted(f for f in d.iterdir() if f.is_file() and f.suffix.lower() == ".bib")
            if bibs:
                comp = _find_companion_xlsx(bibs[0])
                for bf in bibs:
                    items.append((grp, bf, comp))
            else:
                tables = sorted(f for f in d.iterdir() if f.is_file() and f.suffix.lower() in (".xlsx", ".csv", ".tsv"))
                for tf in tables:
                    items.append((grp if len(tables) == 1 else f"{grp}_{tf.stem}", tf, None))
    if not items:
        raise FileNotFoundError("No .bib / .xlsx / .csv / .tsv input files found.")
    return items


def _dedupe_canonical(recs: list[dict[str, Any]]) -> None:
    seen_doi: dict[str, dict[str, Any]] = {}
    merge_fields = ("pmid", "pmcid", "pdf_path", "pdf_sha256", "publisher_url", "title", "year", "journal", "author", "pub_type")
    for r in recs:
        d = r.get("doi") or ""
        if not d:
            continue
        first = seen_doi.get(d)
        if not first:
            seen_doi[d] = r
            continue
        r["canonical_uid"] = first["uid"]
        for k in merge_fields:
            if not first.get(k) and r.get(k):
                first[k] = r[k]
        if first.get("prior_completed") and not r.get("prior_completed"):
            r["prior_completed"] = first["prior_completed"]
        elif r.get("prior_completed") and not first.get("prior_completed"):
            first["prior_completed"] = r["prior_completed"]


def load_generic_inputs(
    inputs: list[str],
    pdf_dirs: list[str] | None = None,
    *,
    recheck: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load records from .bib/.xlsx/.csv/.tsv files or folders and optionally match body PDFs."""
    discovered = discover_inputs(inputs)
    group_counts: dict[str, int] = {}
    for grp, _, _ in discovered:
        group_counts[grp] = group_counts.get(grp, 0) + 1

    scan_dirs: list[tuple[str, Path]] = []
    for grp, src, _ in discovered:
        for sub_name in ("正文 PDF", "pdfs", "PDF"):
            sd = src.parent / sub_name
            if sd.is_dir():
                scan_dirs.append((grp, sd))
        scan_dirs.append((grp, src.parent))
    for raw_pd in (pdf_dirs or []):
        scan_dirs.append(("", Path(raw_pd).expanduser().resolve()))
    pdf_idx = _index_pdfs(scan_dirs)

    manifest: list[dict[str, Any]] = []
    all_recs: list[dict[str, Any]] = []
    for grp, src, comp in discovered:
        uid_pfx = safe_filename_part(grp if group_counts[grp] == 1 else f"{grp}__{src.stem}")
        ext = src.suffix.lower()
        prior_doi, prior_title = _load_prior_map(comp) if comp else ({}, {})
        file_recs: list[dict[str, Any]] = []
        if ext == ".bib":
            _, blocks = split_bib_blocks(src.read_text(encoding="utf-8-sig"))
            for i, (ck, blk) in enumerate(blocks, 1):
                etype, f = parse_bib_fields(blk)
                raw_doi, doi = f.get("doi", ""), norm_doi(f.get("doi"))
                title, url = f.get("title", ""), f.get("url", "")
                pm = prior_doi.get(doi) or prior_title.get(norm_title(title)) or {}
                prev = pm.get("prev_status", "")
                uid = f"{uid_pfx}_{i:04d}"
                file_recs.append({
                    "uid": uid, "canonical_uid": uid, "group": grp, "source_path": str(src),
                    "source_format": "bib", "row_index": i, "number": pm.get("number") or str(i),
                    "cite_key": ck or uid, "title": title, "author": f.get("author", ""),
                    "journal": f.get("journal") or f.get("booktitle") or "", "year": _parse_year(f.get("year")),
                    "doi": doi, "raw_doi": raw_doi, "pmid": _parse_pmid(f.get("pmid"), url),
                    "pmcid": _parse_pmcid(f.get("pmcid"), url, f.get("note")), "publisher_url": url,
                    "pub_type": " ".join(x for x in (etype, f.get("type", ""), f.get("document_type", ""), f.get("publication_type", "")) if x),
                    "raw_pdf_path": pm.get("pdf_path", ""),
                    "prior_completed": "" if recheck else (prev if prev in _PRIOR_DONE_VALUES else ""),
                })
        else:
            headers, rows = _load_table_rows(src)
            col_map, is_supp = _map_headers(headers)
            def _val(row: list[Any], k: str) -> str:
                ci = col_map.get(k)
                return str(row[ci] or "").strip() if ci is not None and ci < len(row) else ""
            for i, row in enumerate(rows, 1):
                raw_doi, doi = _val(row, "doi"), norm_doi(_val(row, "doi"))
                url = _val(row, "url")
                prev = _val(row, "prev_status") if is_supp else ""
                uid = f"{uid_pfx}_{i:04d}"
                file_recs.append({
                    "uid": uid, "canonical_uid": uid, "group": grp, "source_path": str(src),
                    "source_format": ext.lstrip("."), "row_index": i, "number": _val(row, "number") or str(i),
                    "cite_key": _val(row, "cite_key") or uid, "title": _val(row, "title"),
                    "author": _val(row, "author"), "journal": _val(row, "journal"),
                    "year": _parse_year(_val(row, "year")), "doi": doi, "raw_doi": raw_doi,
                    "pmid": _parse_pmid(_val(row, "pmid"), url),
                    "pmcid": _parse_pmcid(_val(row, "pmcid"), url), "publisher_url": url,
                    "pub_type": _val(row, "pub_type"), "raw_pdf_path": _val(row, "pdf_path"),
                    "prior_completed": "" if recheck else (prev if prev in _PRIOR_DONE_VALUES else ""),
                })
        for r in file_recs:
            pdf_p, pdf_sha = _match_pdf(r, src.parent, pdf_idx)
            r["pdf_path"], r["pdf_sha256"] = pdf_p, pdf_sha
        all_recs.extend(file_recs)
        manifest.append({
            "group": grp, "uid_prefix": uid_pfx, "source_path": str(src),
            "source_format": ext.lstrip("."), "companion_xlsx": str(comp) if comp else "",
            "input_count": len(file_recs),
            "matched_pdf_count": sum(1 for r in file_recs if r["pdf_path"]),
            "prior_completed_count": sum(1 for r in file_recs if r["prior_completed"]),
        })
    _dedupe_canonical(all_recs)
    return manifest, all_recs
