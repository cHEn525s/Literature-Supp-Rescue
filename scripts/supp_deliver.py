"""Stage C offline packager & 4-equation validator for `literature-screen.supplement-handoff.v1`.

Reads `_state/` and `_staging/` from an independent work directory (NEVER mutates LS directory),
audits every probe/evidence against the frozen handoff-v1 contract, writes standard handoff folder
(`manifest.json`, `逐条结果.jsonl`, `objects/<sha256>`, `evidence/<sha256>`), and runs full offline verification.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import uuid
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from evidence_store import public_https_url, sha256_bytes
from oncology_extractors import detect_explicit_no_supp
from open_publisher_fetcher import _count_unresolved_controls
from supp_common import norm_doi, read_json, read_jsonl, utc_now
from supp_ledger import load_master

SCHEMA_NAME = "literature-screen.supplement-handoff.v1"
PRODUCER = {"name": "Literature-Supp-Rescue", "version": "0.1.0"}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$")
PMID_RE = re.compile(r"^[1-9][0-9]*$")
PMCID_RE = re.compile(r"^PMC[0-9]+$")
PII_RE = re.compile(r"^S[A-Z0-9]{16}$")

CHANNEL_METHODS: dict[str, set[str]] = {
    "body": {"body_scan"},
    "epmc": {"epmc_metadata", "epmc_xml", "epmc_package"},
    "publisher": {"publisher_api", "publisher_html", "publisher_cdn"},
    "repository": {"repository_api", "repository_html"},
}
FORBIDDEN_MISS_METHODS = frozenset({"publisher_cdn", "epmc_package", "repository_api", "repository_html"})
LS_SUPPORTED_EXTS = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".txt", ".csv", ".rtf", ".zip", ".png", ".jpg", ".jpeg", ".tif", ".tiff",
})
_PRIVATE_HOST_RE = re.compile(r"(?i)(?:^localhost$|^127\.|^10\.|^192\.168\.|^172\.(?:1[6-9]|2\d|3[01])\.|webvpn|vpn\.|\.local$|\.invalid$)")


def _norm_scope(raw: str) -> str:
    s = str(raw or "include").strip().lower()
    if s in ("include_pending", "include+pending"):
        return "include+pending"
    if s == "ai_include":
        return "ai_include"
    return "include"


def _is_safe_public_https(url: str) -> bool:
    u = str(url or "").strip()
    if not u.startswith("https://"):
        return False
    p = urlsplit(u)
    if not p.hostname or _PRIVATE_HOST_RE.search(p.hostname):
        return False
    return True


def _clean_identity(raw: dict[str, Any]) -> dict[str, str]:
    ident: dict[str, str] = {}
    doi = norm_doi(raw.get("doi"))
    if doi:
        ident["doi"] = doi
    pmid = str(raw.get("pmid") or "").strip()
    if PMID_RE.match(pmid):
        ident["pmid"] = pmid
    pmcid = str(raw.get("pmcid") or "").strip().upper()
    if PMCID_RE.match(pmcid):
        ident["pmcid"] = pmcid
    title = " ".join(str(raw.get("title") or "").split())
    if title:
        ident["title"] = title
    return ident


def _clean_route(route: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(route, dict):
        return None
    req = public_https_url(route.get("request_url", ""))
    if not _is_safe_public_https(req):
        return None
    out: dict[str, Any] = {"request_url": req}
    fin = public_https_url(route.get("final_url", "")) if route.get("final_url") else req
    if _is_safe_public_https(fin):
        out["final_url"] = fin
    if route.get("http_status") is not None:
        code = int(route["http_status"])
        if 100 <= code <= 599:
            out["http_status"] = code
    return out


def _downgrade_unknown(probe: dict[str, Any], detail: str) -> dict[str, Any]:
    out = {
        "id": probe["id"], "channel": probe["channel"], "method": probe["method"],
        "checked_at": probe.get("checked_at") or utc_now(),
        "parser_version": probe.get("parser_version") or "lit-supp-rescue/0.1",
        "outcome": "unknown", "facts": {}, "detail": detail,
    }
    rt = _clean_route(probe.get("route"))
    if rt:
        out["route"] = rt
    if probe.get("evidence"):
        out["evidence"] = probe["evidence"]
    return out


def _audit_probe(
    probe: dict[str, Any], doi: str, staging_ev_dir: Path, has_epmc_meta: bool
) -> dict[str, Any]:
    """Enforce frozen handoff-v1 probe invariants; downgrade unverified misses to unknown."""
    p = dict(probe)
    ch, method, outcome = p.get("channel", ""), p.get("method", ""), p.get("outcome", "")
    rt = _clean_route(p.get("route"))
    if rt:
        p["route"] = rt
    else:
        p.pop("route", None)
    evs = [ev for ev in (p.get("evidence") or [])
           if isinstance(ev, dict) and SHA256_RE.match(str(ev.get("sha256", "")))
           and (staging_ev_dir / ev["sha256"]).is_file()]
    if evs:
        p["evidence"] = [{"sha256": e["sha256"], "bytes": (staging_ev_dir / e["sha256"]).stat().st_size,
                          "media_type": str(e.get("media_type") or "application/octet-stream")} for e in evs]
    else:
        p.pop("evidence", None)

    if ch in ("publisher", "epmc", "repository") and outcome in ("found", "miss", "matched"):
        if not rt or not evs or not (200 <= int(rt.get("http_status", 0)) <= 299):
            return _downgrade_unknown(p, "缺少可复核的公开 HTTPS route 或本地证据，降级为 unknown")

    if method in FORBIDDEN_MISS_METHODS and outcome == "miss":
        return _downgrade_unknown(p, f"{method} 按冻结契约不得产出 miss，降级为 unknown")

    if method == "publisher_cdn" and outcome == "found":
        if len(evs) < 2 or evs[0].get("media_type") != "application/json":
            return _downgrade_unknown(p, "publisher_cdn 缺少 2 件有序 JSON/映射证据，降级为 unknown")

    if method == "epmc_xml" and outcome == "miss" and not has_epmc_meta:
        return _downgrade_unknown(p, "缺少独立 epmc_metadata 探针，按冻结契约不签发 epmc_xml miss")

    if method == "publisher_html" and outcome == "miss":
        html_txt = (staging_ev_dir / evs[0]["sha256"]).read_text(encoding="utf-8", errors="replace")
        cov, _ = detect_explicit_no_supp(html_txt, doi) if _count_unresolved_controls(html_txt) == 0 else ("", "")
        if not cov:
            return _downgrade_unknown(p, "HTML 页面无显式无附件声明或空 JSON-LD，按冻结契约降级为 unknown")
        p["facts"] = {**dict(p.get("facts") or {}), "coverage": cov, "unresolved_controls": 0, "reference_count": 0}
    return p


def _expand_epmc_s3_event(ev: dict[str, Any], ident: dict[str, str]) -> dict[str, Any]:
    """Normalize Stage A PMC S3 non-ZIP events into per-ref `epmc_xml` found probes."""
    probes = list(ev.get("probes") or [])
    refs = list(ev.get("references") or [])
    files = list(ev.get("files") or [])
    xml_p = next((p for p in probes if p.get("method") == "epmc_xml" and p.get("outcome") == "found"), None)
    pkg_p = next((p for p in probes if p.get("method") == "epmc_package" and p.get("outcome") == "found"), None)
    is_non_zip_pkg = bool(pkg_p and (not pkg_p.get("evidence") or pkg_p["evidence"][0].get("media_type") != "application/zip"))
    if not xml_p or (not is_non_zip_pkg and not refs):
        return ev

    new_probes = [p for p in probes if p is not xml_p and (not is_non_zip_pkg or p is not pkg_p)]
    ref_to_pid: dict[str, str] = {}
    new_refs = []
    for i, r in enumerate(refs, 1):
        pid = f"epmc_xml_item_{i}"
        ref_to_pid[r["id"]] = pid
        matched = (xml_p.get("facts") or {}).get("matched") or ident
        new_probes.append({
            **xml_p, "id": pid,
            "facts": {"matched": matched, "locator": r["name"], "label": r.get("label") or r["name"]},
        })
        new_refs.append({**r, "probe_ids": [pid]})

    new_files = []
    for f in files:
        pids = [ref_to_pid[b["ref_id"]] for b in (f.get("bindings") or []) if b.get("ref_id") in ref_to_pid]
        if not pids and ref_to_pid:
            pids = [next(iter(ref_to_pid.values()))]
        new_files.append({**f, "probe_ids": list(dict.fromkeys(pids)) or f.get("probe_ids") or []})
    return {**ev, "probes": new_probes, "references": new_refs, "files": new_files}


def _assemble_row(
    entry: dict[str, Any],
    ev_logs: list[dict[str, Any]],
    staging_obj_dir: Path,
    staging_ev_dir: Path,
    *,
    include_body: bool = False,
) -> dict[str, Any] | None:
    """Build one schema-valid handoff-v1 row from ledger entry + evidence logs."""
    sid = str(entry["source_id"])
    ident = _clean_identity(entry)
    if not ident:
        return None
    doi = ident.get("doi", "")

    probes: list[dict[str, Any]] = []
    refs: list[dict[str, Any]] = []
    files_by_sha: dict[str, dict[str, Any]] = {}
    p_seq, r_seq = 0, 0

    for raw_ev in ev_logs:
        ev = _expand_epmc_s3_event(raw_ev, ident)
        has_meta = any(p.get("method") == "epmc_metadata" and p.get("outcome") in ("matched", "found")
                       for p in (ev.get("probes") or []))
        pid_map: dict[str, str] = {}
        rid_map: dict[str, str] = {}

        for p in (ev.get("probes") or []):
            p_seq += 1
            new_pid = f"p{p_seq}"
            pid_map[str(p.get("id") or new_pid)] = new_pid
            audited = _audit_probe({**p, "id": new_pid}, doi, staging_ev_dir, has_meta)
            probes.append(audited)

        for r in (ev.get("references") or []):
            r_seq += 1
            new_rid = f"r{r_seq}"
            rid_map[str(r.get("id") or new_rid)] = new_rid
            mapped_pids = [pid_map[x] for x in (r.get("probe_ids") or []) if x in pid_map]
            if not mapped_pids:
                continue
            ref_obj: dict[str, Any] = {"id": new_rid, "channel": r["channel"], "name": r["name"], "probe_ids": mapped_pids}
            if r.get("label"):
                ref_obj["label"] = str(r["label"])[:240]
            for k in ("page", "url", "package"):
                u = public_https_url(r.get(k, "")) if r.get(k) else ""
                if _is_safe_public_https(u):
                    ref_obj[k] = u
            refs.append(ref_obj)

        dropped_rids: set[str] = set()
        for f in (ev.get("files") or []):
            sha = str(f.get("sha256") or "")
            obj_p = staging_obj_dir / sha
            fname = Path(str(f["name"])).name
            if Path(fname).suffix.lower() not in LS_SUPPORTED_EXTS:
                for b in (f.get("bindings") or []):
                    if b.get("ref_id") in rid_map:
                        dropped_rids.add(rid_map[b["ref_id"]])
                continue
            if not SHA256_RE.match(sha) or not obj_p.is_file():
                continue
            fpids = [pid_map[x] for x in (f.get("probe_ids") or []) if x in pid_map]
            if not fpids:
                continue
            binds = []
            for b in (f.get("bindings") or []):
                if b.get("ref_id") in rid_map:
                    nb: dict[str, Any] = {"ref_id": rid_map[b["ref_id"]]}
                    if b.get("member") and b.get("member_sha256"):
                        nb["member"], nb["member_sha256"] = b["member"], b["member_sha256"]
                    binds.append(nb)
            cur = files_by_sha.get(sha)
            if not cur:
                files_by_sha[sha] = {
                    "sha256": sha, "bytes": obj_p.stat().st_size, "name": fname,
                    "probe_ids": list(dict.fromkeys(fpids)), "bindings": binds,
                }
            else:
                cur["probe_ids"] = list(dict.fromkeys([*cur["probe_ids"], *fpids]))
                for b in binds:
                    if b not in cur["bindings"]:
                        cur["bindings"].append(b)
        if dropped_rids:
            drop_pids = {pid for r in refs if r["id"] in dropped_rids for pid in r["probe_ids"]}
            refs = [r for r in refs if r["id"] not in dropped_rids]
            kept_ref_pids = {pid for r in refs for pid in r["probe_ids"]}
            kept_file_pids = {pid for f in files_by_sha.values() for pid in f["probe_ids"]}
            orphan_pids = drop_pids - kept_ref_pids - kept_file_pids
            probes = [p for p in probes if p["id"] not in orphan_pids]

    if include_body:
        bf = entry.get("body_probe_facts") or {}
        b_state = (entry.get("body") or {}).get("state", "")
        if b_state in ("found", "miss") and bf.get("pdf_sha256") and (
            (b_state == "found" and bf.get("locator") and bf.get("quote"))
            or (b_state == "miss" and bf.get("text_digest") and bf.get("match_count") == 0)
        ):
            p_seq += 1
            probes.append({
                "id": f"p{p_seq}", "channel": "body", "method": "body_scan",
                "checked_at": utc_now(), "parser_version": "lit-supp-rescue/0.1",
                "outcome": b_state, "facts": bf,
            })

    # Align publisher_api probe.facts.locator with reference url/name & verify optional publisher_url
    ref_by_pid: dict[str, dict[str, Any]] = {}
    for r in refs:
        for pid in r.get("probe_ids") or []:
            ref_by_pid.setdefault(pid, r)
    verified_pub_url = ""
    for p in probes:
        if p["method"] == "publisher_html" and p["outcome"] in ("found", "miss"):
            fu = (p.get("route") or {}).get("final_url", "")
            if _is_safe_public_https(fu):
                verified_pub_url = fu
        elif p["method"] == "publisher_api" and p["outcome"] == "found" and p.get("evidence"):
            ev_p = staging_ev_dir / p["evidence"][0]["sha256"]
            if ev_p.is_file():
                try:
                    ev_data = read_json(ev_p)
                except Exception:
                    ev_data = {}
                au = public_https_url(ev_data.get("article_url", "")) if ev_data.get("article_url") else ""
                if _is_safe_public_https(au):
                    verified_pub_url = au
                r = ref_by_pid.get(p["id"])
                if r and p["facts"].get("locator") not in {r.get("url"), r.get("name"), r.get("label")}:
                    atts = [a for a in (ev_data.get("attachments") or []) if isinstance(a, dict)]
                    att_urls = {a.get("url") for a in atts}
                    att_names = {a.get("name") for a in atts}
                    if r.get("url") and r["url"] in att_urls:
                        p["facts"]["locator"] = r["url"]
                    elif r.get("name") and r["name"] in att_names:
                        p["facts"]["locator"] = r["name"]

    if not probes:
        return None

    channels: dict[str, dict[str, Any]] = {}
    for ch in ("body", "epmc", "publisher"):
        ch_probes = [p for p in probes if p["channel"] == ch]
        if not ch_probes:
            continue
        for st in ("found", "miss", "unknown"):
            hit_ids = [p["id"] for p in ch_probes if p["outcome"] == st]
            if hit_ids:
                channels[ch] = {"state": st, "probe_ids": hit_ids}
                break

    row: dict[str, Any] = {
        "source_id": sid, "identity": ident, "channels": channels,
        "references": refs, "files": list(files_by_sha.values()), "probes": probes,
    }
    if ident.get("pmcid") and any(p["channel"] == "epmc" and p["outcome"] in ("found", "miss", "matched") for p in probes):
        row["pmcid"] = ident["pmcid"]
    if verified_pub_url and "doi.org/" not in verified_pub_url and "els-cdn.com" not in verified_pub_url:
        row["publisher_url"] = verified_pub_url
    return row


def _check_file_sha(path: Path, expected_sha: str, expected_bytes: int, errors: list[str], tag: str) -> None:
    if path.is_symlink() or not path.is_file():
        errors.append(f"{tag}: missing or symlink ({path.name})")
        return
    data = path.read_bytes()
    if len(data) != expected_bytes:
        errors.append(f"{tag}: bytes mismatch ({len(data)} != {expected_bytes})")
    if sha256_bytes(data) != expected_sha:
        errors.append(f"{tag}: sha256 mismatch")


def validate_handoff_package(pkg_dir: Path, *, schema_path: Path | None = None) -> dict[str, Any]:
    """Run 4-equation offline verification against frozen handoff-v1 contract."""
    errors: list[str] = []
    pdir = Path(pkg_dir).expanduser().resolve()
    manifest_p = pdir / "manifest.json"
    jsonl_p = pdir / "逐条结果.jsonl"
    if not manifest_p.is_file() or not jsonl_p.is_file():
        return {"ok": False, "errors": ["missing manifest.json or 逐条结果.jsonl"], "stats": {}}

    manifest = read_json(manifest_p)
    raw_jsonl = jsonl_p.read_bytes()
    if b"\r\n" in raw_jsonl or (raw_jsonl and not raw_jsonl.endswith(b"\n")):
        errors.append("逐条结果.jsonl must use LF line endings with trailing LF")
    if manifest.get("schema") != SCHEMA_NAME:
        errors.append(f"invalid schema: {manifest.get('schema')}")
    if manifest.get("results_sha256") != sha256_bytes(raw_jsonl):
        errors.append("results_sha256 mismatch")

    lines = [ln for ln in raw_jsonl.decode("utf-8").split("\n") if ln]
    rows = [json.loads(ln) for ln in lines]
    if manifest.get("record_count") != len(rows):
        errors.append(f"record_count mismatch ({manifest.get('record_count')} != {len(rows)})")

    # Optional Draft 2020-12 jsonschema check when installed & schema_path provided
    schema_checked = False
    if schema_path and schema_path.is_file():
        try:
            import jsonschema
            schema = read_json(schema_path)
            v = jsonschema.Draft202012Validator(schema)
            for err in v.iter_errors(manifest):
                errors.append(f"schema(manifest): {err.message}")
            for i, row in enumerate(rows):
                for err in v.iter_errors(row):
                    errors.append(f"schema(row {i} {row.get('source_id')}): {err.message}")
            schema_checked = True
        except ImportError:
            pass

    seen_sids: set[str] = set()
    used_objs: set[str] = set()
    used_evs: set[str] = set()
    ch_counts: Counter[str] = Counter()
    total_files = 0

    for row in rows:
        sid = str(row.get("source_id") or "")
        if not sid or sid in seen_sids:
            errors.append(f"duplicate or empty source_id: {sid}")
            continue
        seen_sids.add(sid)
        pids = {p["id"]: p for p in (row.get("probes") or []) if p.get("id")}
        rids = {r["id"]: r for r in (row.get("references") or []) if r.get("id")}
        if len(pids) != len(row.get("probes") or []) or not pids:
            errors.append(f"{sid}: empty or duplicate probe IDs")
        for ch, claim in (row.get("channels") or {}).items():
            if ch not in ("body", "epmc", "publisher"):
                errors.append(f"{sid}: invalid channel key {ch}")
            ch_counts[f"{ch}:{claim.get('state')}"] += 1
            for pid in (claim.get("probe_ids") or []):
                if pid not in pids:
                    errors.append(f"{sid}: channel {ch} dangling probe_id {pid}")
        for pid, pr in pids.items():
            ch, mth, outc = pr.get("channel"), pr.get("method"), pr.get("outcome")
            if mth not in CHANNEL_METHODS.get(ch, set()):
                errors.append(f"{sid}/{pid}: invalid channel/method {ch}/{mth}")
            if mth in FORBIDDEN_MISS_METHODS and outc == "miss":
                errors.append(f"{sid}/{pid}: forbidden miss on {mth}")
            rt = pr.get("route") or {}
            for uk in ("request_url", "final_url"):
                if rt.get(uk) and not _is_safe_public_https(rt[uk]):
                    errors.append(f"{sid}/{pid}: unsafe route {uk}")
            for ev in (pr.get("evidence") or []):
                used_evs.add(ev["sha256"])
                _check_file_sha(pdir / "evidence" / ev["sha256"], ev["sha256"], ev["bytes"], errors, f"{sid}/{pid}/ev")
            if mth == "publisher_cdn" and outc == "found":
                evs = pr.get("evidence") or []
                if len(evs) < 2 or evs[0].get("media_type") != "application/json":
                    errors.append(f"{sid}/{pid}: publisher_cdn requires >=2 evidence with JSON first")
        for r in (row.get("references") or []):
            for pid in (r.get("probe_ids") or []):
                if pid not in pids:
                    errors.append(f"{sid}/{r['id']}: dangling probe_id {pid}")
        for f in (row.get("files") or []):
            total_files += 1
            used_objs.add(f["sha256"])
            obj_p = pdir / "objects" / f["sha256"]
            _check_file_sha(obj_p, f["sha256"], f["bytes"], errors, f"{sid}/{f['name']}")
            for pid in (f.get("probe_ids") or []):
                if pid not in pids:
                    errors.append(f"{sid}/{f['name']}: dangling probe_id {pid}")
            for b in (f.get("bindings") or []):
                if b.get("ref_id") not in rids:
                    errors.append(f"{sid}/{f['name']}: dangling ref_id {b.get('ref_id')}")
                if b.get("member") and obj_p.is_file():
                    try:
                        with zipfile.ZipFile(obj_p) as zf:
                            mbytes = zf.read(b["member"])
                            if sha256_bytes(mbytes) != b.get("member_sha256"):
                                errors.append(f"{sid}/{f['name']}: ZIP member sha mismatch {b['member']}")
                    except Exception as exc:
                        errors.append(f"{sid}/{f['name']}: ZIP verify error {exc}")

    # Equation 4: no orphan files in objects/ or evidence/
    for folder, used in (("objects", used_objs), ("evidence", used_evs)):
        d = pdir / folder
        if d.is_dir():
            extras = [p.name for p in d.iterdir() if p.name not in used]
            if extras:
                errors.append(f"orphan files in {folder}/: {len(extras)}")

    return {
        "ok": len(errors) == 0,
        "schema_checked": schema_checked,
        "errors": errors,
        "stats": {
            "rows": len(rows), "files": total_files,
            "unique_objects": len(used_objs), "unique_evidence": len(used_evs),
            "channels": dict(ch_counts),
        },
    }


def deliver_handoff_package(
    work_dir: str,
    *,
    out_dir: str = "",
    package_id: str = "",
    mode: str = "ready_only",
    include_body: bool = False,
    schema_path: str = "",
) -> dict[str, Any]:
    """Assemble and validate a frozen `literature-screen.supplement-handoff.v1` folder."""
    wdir = Path(work_dir).expanduser().resolve()
    state_dir = wdir / "_state"
    staging_obj = wdir / "_staging" / "objects"
    staging_ev = wdir / "_staging" / "evidence"
    master = load_master(state_dir)
    project_id = str(master.get("ls_project_id") or "").strip()
    if not ID_RE.match(project_id):
        raise ValueError(f"Invalid ls_project_id in supp_master.json: {project_id!r}")

    ev_by_sid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in read_jsonl(state_dir / "supp_evidence_log.jsonl"):
        if rec.get("source_id"):
            ev_by_sid[str(rec["source_id"])].append(rec)

    rows: list[dict[str, Any]] = []
    skipped_unready = 0
    for entry in master.get("entries", []):
        sid = str(entry["source_id"])
        row = _assemble_row(entry, ev_by_sid.get(sid, []), staging_obj, staging_ev, include_body=include_body)
        if not row:
            continue
        has_actionable = bool(
            row["files"]
            or row["references"]
            or any(c.get("state") in ("found", "miss") for c in row["channels"].values())
        )
        if mode == "ready_only" and not has_actionable:
            skipped_unready += 1
            continue
        rows.append(row)

    if not rows:
        raise RuntimeError("No eligible rows to package (check --mode all_observed if only unknown probes exist).")

    pkg_id = package_id or f"lsr-{utc_now().replace(':', '').replace('-', '')}-{uuid.uuid4().hex[:8]}"
    dest = Path(out_dir).expanduser().resolve() if out_dir else (wdir / "handoff_packages" / pkg_id)
    (dest / "objects").mkdir(parents=True, exist_ok=True)
    (dest / "evidence").mkdir(parents=True, exist_ok=True)

    # Copy only referenced content-addressed objects & evidence
    copied_obj, copied_ev = set(), set()
    for row in rows:
        for f in row["files"]:
            sha = f["sha256"]
            if sha not in copied_obj:
                shutil.copy2(staging_obj / sha, dest / "objects" / sha)
                copied_obj.add(sha)
        for p in row["probes"]:
            for ev in (p.get("evidence") or []):
                sha = ev["sha256"]
                if sha not in copied_ev:
                    shutil.copy2(staging_ev / sha, dest / "evidence" / sha)
                    copied_ev.add(sha)

    jsonl_bytes = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows).encode("utf-8")
    (dest / "逐条结果.jsonl").write_bytes(jsonl_bytes)
    manifest = {
        "schema": SCHEMA_NAME,
        "package_id": pkg_id,
        "project_id": project_id,
        "created_at": utc_now(),
        "producer": PRODUCER,
        "scope": _norm_scope(master.get("scope", "include")),
        "record_count": len(rows),
        "results_sha256": sha256_bytes(jsonl_bytes),
    }
    (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    sp = Path(schema_path).expanduser().resolve() if schema_path else None
    check = validate_handoff_package(dest, schema_path=sp)
    return {
        "package_dir": str(dest), "package_id": pkg_id, "project_id": project_id,
        "mode": mode, "skipped_unready": skipped_unready, "validation": check,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage C handoff-v1 offline packager & validator.")
    ap.add_argument("--work-dir", default="", help="Work directory containing _state/ and _staging/")
    ap.add_argument("--out-dir", default="", help="Optional output handoff directory")
    ap.add_argument("--package-id", default="", help="Optional custom package_id")
    ap.add_argument("--mode", default="ready_only", choices=("ready_only", "all_observed"))
    ap.add_argument("--include-body", action="store_true", help="Include aligned body_scan probes")
    ap.add_argument("--schema", default="", help="Optional path to handoff-v1.schema.json for Draft 2020-12 check")
    ap.add_argument("--verify-only", default="", help="Only validate an existing handoff package directory")
    args = ap.parse_args()
    sp = Path(args.schema).expanduser().resolve() if args.schema else None
    if args.verify_only:
        out = validate_handoff_package(Path(args.verify_only), schema_path=sp)
    else:
        if not args.work_dir:
            ap.error("--work-dir is required unless --verify-only is specified")
        out = deliver_handoff_package(
            args.work_dir, out_dir=args.out_dir, package_id=args.package_id,
            mode=args.mode, include_body=args.include_body, schema_path=args.schema,
        )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if not (out.get("ok") if args.verify_only else out["validation"]["ok"]):
        sys.exit(1)


if __name__ == "__main__":
    main()
