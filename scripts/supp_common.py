"""Shared helpers: DOI hygiene, oncology publisher routing, atomic JSON/JSONL IO."""
from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
PREFIX_PUBLISHER: dict[str, str] = {
    "10.1016": "Elsevier",
    "10.1200": "ASCO",
    "10.1093": "OUP",
    "10.1007": "Springer",
    "10.1038": "Nature",
    "10.1186": "BMC",
    "10.1245": "Springer",
    "10.1002": "Wiley",
    "10.1111": "Wiley",
    "10.1056": "NEJM",
    "10.1097": "LWW",
    "10.1001": "JAMA",
    "10.1158": "AACR",
    "10.1136": "BMJ",
    "10.1159": "Karger",
    "10.1080": "TandF",
    "10.1634": "OUP",
    "10.3389": "Frontiers",
    "10.3390": "MDPI",
    "10.1371": "PLOS",
    "10.4103": "LWW",
}
OPEN_SUPP_PUBLISHERS = frozenset({"Springer", "Nature", "BMC", "Frontiers", "MDPI", "PLOS"})


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm_doi(raw: str | None) -> str:
    s = str(raw or "").strip()
    s = re.sub(r"[\u200b-\u200d\ufeff\s]+", "", s)
    s = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)+", "", s, flags=re.I)
    s = re.sub(r"(?:pt-article|\[doi\]|\[pii\]|</?[^>]+>)$", "", s, flags=re.I)
    s = s.split("?", 1)[0].split("#", 1)[0].rstrip(".,;)")
    if not DOI_RE.match(s):
        return ""
    return s.lower()


def doi_prefix(doi: str) -> str:
    return doi.split("/", 1)[0] if "/" in doi else ""


def classify_publisher(doi: str, url: str = "") -> str:
    pref = doi_prefix(norm_doi(doi))
    if pref in PREFIX_PUBLISHER:
        return PREFIX_PUBLISHER[pref]
    u = (url or "").lower()
    for token, pub in (
        ("sciencedirect", "Elsevier"), ("elsevier", "Elsevier"), ("thelancet", "Elsevier"),
        ("ascopubs", "ASCO"), ("nejm.org", "NEJM"), ("oup.com", "OUP"),
        ("jamanetwork", "JAMA"), ("springer", "Springer"), ("nature.com", "Nature"),
        ("wiley.com", "Wiley"), ("lww.com", "LWW"), ("aacrjournals", "AACR"),
        ("bmj.com", "BMJ"), ("tandfonline", "TandF"), ("frontiersin", "Frontiers"),
    ):
        if token in u:
            return pub
    return "Other"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def norm_title(title: str | None) -> str:
    s = unicodedata.normalize("NFKC", str(title or "")).lower()
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", s)


def safe_filename_part(text: Any) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", str(text or "").strip())


def split_bib_blocks(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Losslessly split BibTeX text into (preamble, [(cite_key, raw_block), ...])."""
    blocks, preamble, i, n, first_at = [], "", 0, len(text), True
    while i < n:
        m = re.search(r"(?m)^\s*@([a-zA-Z]+)\s*\{", text[i:])
        if not m:
            break
        start = i + m.start()
        if first_at and start > 0:
            preamble = text[:start]
        first_at = False
        depth, j = 0, i + m.end() - 1
        while j < n:
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        while j < n and text[j] in "\r\n":
            j += 1
        blk = text[start:j]
        km = re.match(r"\s*@[a-zA-Z]+\s*\{\s*([^,\s]+)\s*,", blk)
        blocks.append((km.group(1) if km else "", blk))
        i = j
    return preamble, blocks


def preferred_python_exe(kit_root: Path | None = None) -> str:
    root = kit_root or Path(__file__).resolve().parent.parent
    sub = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
    for cand in (root / ".venv" / sub, root.parent / ".venv" / sub, Path.home() / ".scansci-pdf" / "venv" / sub):
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return sys.executable


def append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
