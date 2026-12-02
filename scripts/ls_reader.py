"""Read-only adapter for Literature-Screen project directories."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from supp_common import norm_doi, read_json


def resolve_project_dir(path_str: str) -> Path:
    """Accept either a Literature-Screen workspace root or a specific project folder."""
    p = Path(path_str).expanduser().resolve()
    if (p / "project.json").is_file():
        return p
    projects_dir = p / "projects"
    if projects_dir.is_dir():
        active = projects_dir / ".active.json"
        if active.is_file():
            pid = read_json(active).get("project_id", "")
            for cand in sorted(projects_dir.glob("*__prj_*/project.json")):
                if cand.parent.name.endswith("__" + pid):
                    return cand.parent
        cands = sorted(projects_dir.glob("*__prj_*/project.json"))
        if len(cands) == 1:
            return cands[0].parent
        if cands:
            raise ValueError(f"Multiple LS projects found under {projects_dir}; pass a specific project folder.")
    raise FileNotFoundError(f"No Literature-Screen project.json found at {p}")


def _replay_decisions(proj_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    dec_root = proj_dir / "screening" / "decisions"
    if not dec_root.is_dir():
        return out
    for sid_dir in dec_root.iterdir():
        if not sid_dir.is_dir():
            continue
        events = sorted(sid_dir.glob("*.json"))
        if not events:
            continue
        try:
            ev = read_json(events[-1])
            state = (ev.get("after") or {}).get("state")
            if ev.get("source_id") and state:
                out[str(ev["source_id"])] = str(state)
        except Exception:
            continue
    return out


def _load_ai_recommendations(proj_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    rec_dir = proj_dir / "screening" / "records"
    if not rec_dir.is_dir():
        return out
    for fp in rec_dir.glob("*.json"):
        try:
            d = read_json(fp)
            rec = d.get("recommendation") or ""
            if rec:
                out[fp.stem] = str(rec)
        except Exception:
            continue
    return out


def load_ls_records(proj_dir: Path, scope: str = "include") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read LS project metadata and filter entries by scope (strictly read-only)."""
    meta = read_json(proj_dir / "project.json")
    index = read_json(proj_dir / "screening" / "index.json")
    decisions = _replay_decisions(proj_dir)
    ai_recs = _load_ai_recommendations(proj_dir) if scope == "ai_include" else {}
    supp_dir = proj_dir / "supplementary" / "records"
    obj_dir = proj_dir / "library" / "objects"
    text_cache_dir = proj_dir / "screening" / "cache" / "text"

    selected: list[dict[str, Any]] = []
    for row in index.get("records", []):
        sid = str(row.get("source_id") or "")
        dec = decisions.get(sid) or str(row.get("decision_status") or "unreviewed")
        ai_rec = ai_recs.get(sid, "")
        if scope == "include" and dec != "include":
            continue
        if scope == "include_pending" and dec not in ("include", "pending"):
            continue
        if scope == "ai_include" and not (dec in ("include", "pending") or (dec == "unreviewed" and ai_rec == "include")):
            continue

        supp_path = supp_dir / f"{sid}.json"
        existing_supp = read_json(supp_path) if supp_path.is_file() else {}
        pdf_sha = str(row.get("pdf_sha256") or "")
        pdf_path = obj_dir / f"{pdf_sha}.pdf" if pdf_sha else Path()
        selected.append({
            "source_id": sid,
            "number": row.get("number", ""),
            "title": str(row.get("title") or ""),
            "doi": norm_doi(row.get("doi")),
            "raw_doi": str(row.get("doi") or ""),
            "pmid": str(row.get("pmid") or "").strip(),
            "year": row.get("year", ""),
            "journal": str(row.get("journal") or ""),
            "decision": dec,
            "ai_recommendation": ai_rec,
            "pdf_sha256": pdf_sha,
            "pdf_path": str(pdf_path) if pdf_sha and pdf_path.is_file() else "",
            "text_cache_dir": str(text_cache_dir) if text_cache_dir.is_dir() else "",
            "ls_supp_status": str(existing_supp.get("status") or "unchecked"),
            "ls_pmcid": str(existing_supp.get("pmcid") or ""),
            "ls_publisher_url": str(existing_supp.get("publisher_url") or ""),
            "ls_files_count": len(existing_supp.get("files") or []),
            "ls_references": existing_supp.get("references") or [],
            "ls_channels": existing_supp.get("channels") or {},
        })
    return meta, selected
