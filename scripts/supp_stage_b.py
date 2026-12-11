"""Stage B batch runner (Campus / EasyConnect): B1 (Elsevier API + CDN) -> B2 (Publisher Direct) -> B3 (ego-browser).

Strict compliance:
- Zero hardcoded school names/domains/accounts (reads optional local preset JSON only).
- Restores clean public https:// URLs when logging or ingesting browser packets.
- Multi-publisher interleaving, >=35s per-publisher cooldown, breather pauses, and 2-paper stop-loss (no hard quota caps).
- Human-in-the-loop `ego-browser` export & independent `ingest-ego` verification (no CAPTCHA bypass).
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from elsevier_supp_b1 import _record_result, _validate_and_store_file, run_elsevier_b1, run_elsevier_cdn
from evidence_store import make_probe, public_https_url, restore_public_url, sanitize_html_evidence, store_artifact, store_json_evidence
from oncology_extractors import detect_explicit_no_supp, direct_supplement_urls, extract_oncology_candidates
from open_publisher_fetcher import _count_unresolved_controls, _download_candidate, _is_empty_spa_shell, _verify_html_identity
from supp_common import norm_doi, preferred_python_exe, read_json, read_jsonl, utc_now, write_json
from supp_ledger import VALID_FILTERS, load_master, next_queue, route_failures, summarize
from supp_finder import is_blocked_page

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
_GENERIC_INST_RES = (
    re.compile(r"access\s+provided\s+by\s+[a-z0-9\u4e00-\u9fff]", re.I),
    re.compile(r'"institution(?:name|Name)"\s*:\s*"[^"]{3,}"'),
    re.compile(r'class=["\'][^"\']*institution-name[^"\']*["\'][^>]*>\s*[^<\s]{3,}', re.I),
    re.compile(r'data-test=["\']institution-name["\'][^>]*>\s*[^<\s]{3,}', re.I),
)


def load_local_preset(preset_path: str = "") -> dict[str, Any]:
    """Load optional local school preset without embedding any private defaults in repo."""
    candidates: list[Path] = []
    if preset_path:
        candidates.append(Path(preset_path).expanduser())
    else:
        candidates.append(SCRIPTS_DIR.parent.parent / "Literature-Rescue" / "presets" / "my_school.local.json")
    for p in candidates:
        if p.is_file():
            try:
                return read_json(p)
            except Exception:
                return {}
    return {}


def preset_inst_markers(preset: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for k in ("school_name", "school_name_en"):
        v = str(preset.get(k) or "").strip()
        if v and "填写你的高校" not in v and "your university" not in v.lower():
            out.append(v)
    return out


def has_institution_identity(html: str, inst_markers: list[str] | None = None) -> bool:
    head = (html or "")[:45000]
    low = head.lower()
    if any(m and m.lower() in low for m in (inst_markers or [])):
        return True
    return any(p.search(head) for p in _GENERIC_INST_RES)


def is_cas_redirect(resp: requests.Response) -> bool:
    low_u = (resp.url or "").lower()
    return any(k in low_u for k in ("authserver", "sso/login", "/cas/")) or "统一身份认证" in (resp.text or "")[:4000]


def build_campus_session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8"})
    return s


def _sanitize_campus_html(html: str, inst_markers: list[str] | None = None) -> bytes:
    """Sanitize HTML and scrub local institution names before storing evidence."""
    cleaned = html or ""
    for m in (inst_markers or []):
        if m and len(m) >= 3:
            cleaned = re.sub(re.escape(m), "[INSTITUTION]", cleaned, flags=re.I)
    return sanitize_html_evidence(cleaned)


def fetch_campus_oncology_paper(
    session: requests.Session,
    entry: dict[str, Any],
    objects_dir: Path,
    evidence_dir: Path,
    *,
    inst_markers: list[str] | None = None,
    expand_repos: bool = True,
) -> dict[str, Any]:
    """Fetch supplements for one B2 campus/EasyConnect direct paper."""
    doi = norm_doi(entry.get("doi"))
    pub = entry.get("publisher") or ""
    body_sha = entry.get("pdf_sha256", "")
    hint_urls = list(dict.fromkeys([*(entry.get("body_urls") or []), *(entry.get("relation_urls") or [])]))
    targets = direct_supplement_urls(doi, pub, hint_urls)
    landing = entry.get("publisher_url") or (f"https://doi.org/{doi}" if doi else "")
    if landing and landing not in targets:
        targets.append(landing)
    if not targets:
        return {"status": "failed", "reason": "fetch_failed", "probes": [], "references": [], "files": []}

    last_res: dict[str, Any] = {"status": "failed", "reason": "fetch_failed", "probes": [], "references": [], "files": []}
    for idx, pub_target in enumerate(targets, 1):
        pid = f"b2_pub_{idx}"
        try:
            resp = session.get(pub_target, timeout=(8, 25), allow_redirects=True)
        except Exception as exc:
            last_res = {"status": "failed", "reason": "fetch_failed", "references": [], "files": [], "probes": [make_probe(
                probe_id=pid, channel="publisher", method="publisher_html", outcome="unknown",
                facts={}, request_url=public_https_url(pub_target), detail=f"校园网请求失败: {type(exc).__name__}",
            )]}
            continue
        pub_final = restore_public_url(resp.url, fallback_public_url=pub_target)
        if is_cas_redirect(resp):
            return {"status": "failed", "reason": "campus_not_recognized", "references": [], "files": [], "probes": [make_probe(
                probe_id=pid, channel="publisher", method="publisher_html", outcome="unknown",
                facts={}, request_url=public_https_url(pub_target), detail="触发校园统一身份认证跳转，需重新登录",
            )]}
        if resp.status_code in (401, 403, 429) or is_blocked_page(resp.text):
            last_res = {"status": "failed", "reason": "blocked_cf", "references": [], "files": [], "probes": [make_probe(
                probe_id=pid, channel="publisher", method="publisher_html", outcome="unknown",
                facts={}, request_url=public_https_url(pub_target), final_url=pub_final,
                http_status=resp.status_code, detail=f"页面受限或反爬验证 (HTTP {resp.status_code})",
            )]}
            continue
        if resp.status_code != 200:
            last_res = {"status": "failed", "reason": "fetch_failed", "references": [], "files": [], "probes": [make_probe(
                probe_id=pid, channel="publisher", method="publisher_html", outcome="unknown",
                facts={}, request_url=public_https_url(pub_target), final_url=pub_final,
                http_status=resp.status_code, detail=f"出版社页面 HTTP {resp.status_code}",
            )]}
            continue

        basis, matched = _verify_html_identity(resp.text, entry)
        if not basis:
            last_res = {"status": "failed", "reason": "campus_not_recognized", "references": [], "files": [], "probes": [make_probe(
                probe_id=pid, channel="publisher", method="publisher_html", outcome="unknown",
                facts={}, request_url=public_https_url(pub_target), final_url=pub_final,
                http_status=200, detail="页面未能核对文章 DOI 或完整题名",
            )]}
            continue

        cands = extract_oncology_candidates(resp.text, pub_final or pub_target, doi=doi, publisher=pub,
                                            original_url=pub_target, expand_repos=expand_repos)
        sanitized_bytes = _sanitize_campus_html(resp.text, inst_markers)
        html_art = store_artifact(evidence_dir, sanitized_bytes, "text/html")
        if cands:
            base_u = pub_final or pub_target
            raw_hrefs = {
                urljoin(base_u, str(a["href"]).strip()): str(a["href"]).strip()
                for a in BeautifulSoup(sanitized_bytes.decode("utf-8", errors="replace"), "lxml").find_all("a", href=True)
            }
            probes, refs, files = [], [], []
            for c_i, cand in enumerate(cands, 1):
                c_pid, rid = f"{pid}_{c_i}", f"{pid}_ref_{c_i}"
                pub_cand_u = restore_public_url(cand.url, fallback_public_url=cand.url)
                locator = raw_hrefs.get(cand.url) or raw_hrefs.get(pub_cand_u) or (cand.link_text or "").strip() or pub_cand_u
                label = (cand.link_text or cand.filename or f"supp_{c_i}")[:240]
                probes.append(make_probe(
                    probe_id=c_pid, channel="publisher", method="publisher_html", outcome="found",
                    facts={"matched": matched, "locator": locator, "label": label},
                    request_url=public_https_url(pub_target), final_url=pub_final, http_status=200, evidence=[html_art],
                ))
                dl_cand = type(cand)(**{**cand.__dict__, "url": pub_cand_u})
                refs.append({"id": rid, "channel": "publisher", "name": cand.filename or f"supp_{c_i}",
                             "label": label, "page": pub_final or public_https_url(pub_target),
                             "url": pub_cand_u, "probe_ids": [c_pid]})
                fobj = _download_candidate(session, dl_cand, body_sha, objects_dir, pub_target)
                if fobj:
                    files.append({"sha256": fobj["sha256"], "bytes": fobj["bytes"], "name": fobj["name"],
                                  "probe_ids": [c_pid], "bindings": [{"ref_id": rid}]})
            if files and len(files) == len(refs):
                return {"status": "rescued", "reason": "ok", "probes": probes, "references": refs, "files": files}
            return {"status": "failed", "reason": "fetch_failed", "probes": probes, "references": refs, "files": files}

        soup = BeautifulSoup(resp.text, "lxml")
        unresolved = _count_unresolved_controls(resp.text)
        cov, _ = detect_explicit_no_supp(resp.text, doi) if (unresolved == 0 and not _is_empty_spa_shell(soup, resp.text)) else ("", "")
        if cov:
            pr = make_probe(
                probe_id=pid, channel="publisher", method="publisher_html", outcome="miss",
                facts={"matched": matched, "identity_basis": basis, "surface": "publisher_article_fulltext",
                       "coverage": cov, "unresolved_controls": 0, "reference_count": 0},
                request_url=public_https_url(pub_target), final_url=pub_final, http_status=200, evidence=[html_art],
            )
            return {"status": "confirmed_no_supp", "reason": "confirmed_no_supp", "probes": [pr], "references": [], "files": []}

        inst_ok = has_institution_identity(resp.text, inst_markers)
        reason = "fetch_failed" if inst_ok else "campus_not_recognized"
        detail = (
            "页面未显示补充材料模块且无显式无附件声明（记 unknown 转 B3 / ego-browser 复核）"
            if inst_ok else "未识别机构订阅身份且未发现公开附件链接（严禁误判无附件，转 B3）"
        )
        last_res = {"status": "failed", "reason": reason, "references": [], "files": [], "probes": [make_probe(
            probe_id=pid, channel="publisher", method="publisher_html", outcome="unknown",
            facts={}, request_url=public_https_url(pub_target), final_url=pub_final,
            http_status=200, evidence=[html_art], detail=detail,
        )]}
    return last_res


def run_campus_b2(
    work_dir: Path,
    session: requests.Session,
    *,
    preset: dict[str, Any] | None = None,
    min_host_interval: float | None = None,
    delay_min: float | None = None,
    delay_max: float | None = None,
    breather_every: int | None = None,
    breather_sec: int | None = None,
    triage_filter: str = "default",
    do_route: bool = True,
    expand_repos: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run B2 campus/EasyConnect direct queue with interleaving, >=35s cooldown, breather & 2-paper stop-loss."""
    pr = preset or {}
    b2p = (pr.get("pacing") or {}).get("b2_campus_direct") or {}
    inst_markers = preset_inst_markers(pr)

    min_gap = float(min_host_interval if min_host_interval is not None else b2p.get("min_host_interval_sec", 35.0))
    dmin = float(delay_min if delay_min is not None else b2p.get("delay_min_sec", 8.0))
    dmax = max(dmin, float(delay_max if delay_max is not None else b2p.get("delay_max_sec", 16.0)))
    br_every = int(breather_every if breather_every is not None else b2p.get("breather_every", 20))
    br_sec = int(breather_sec if breather_sec is not None else b2p.get("breather_sec", 240))

    state_dir = work_dir / "_state"
    objects_dir, evidence_dir = work_dir / "_staging" / "objects", work_dir / "_staging" / "evidence"
    queue = next_queue(state_dir, "B2", triage_filter=triage_filter)
    pub_totals = Counter(str(e.get("publisher") or "Other") for e in queue)
    pub_state: dict[str, dict[str, int | bool]] = defaultdict(lambda: {"tried": 0, "cf": 0, "unrec": 0, "stop": False})
    last_pub_ts: dict[str, float] = {}

    counts: Counter[str] = Counter()
    files_saved, processed, stopped_publishers = 0, 0, []

    for entry in queue:
        pub = str(entry.get("publisher") or "Other")
        st = pub_state[pub]
        if st["stop"]:
            continue
        if pub_totals[pub] >= 3 and st["tried"] == 2 and (st["cf"] == 2 or st["unrec"] == 2):
            st["stop"] = True
            stopped_publishers.append(pub)
            continue

        if processed > 0 and br_every > 0 and br_sec > 0 and processed % br_every == 0:
            sleep_fn(br_sec)
        elif pub in last_pub_ts and min_gap > 0:
            wait = min_gap - (clock_fn() - last_pub_ts[pub])
            if wait > 0:
                sleep_fn(wait)
        elif last_pub_ts and dmax > 0:
            sleep_fn(random.uniform(dmin, dmax))

        last_pub_ts[pub] = clock_fn()
        res = fetch_campus_oncology_paper(
            session, entry, objects_dir, evidence_dir,
            inst_markers=inst_markers, expand_repos=expand_repos,
        )
        _record_result(state_dir, entry, "B2", res, source="campus_direct")
        processed += 1
        st["tried"] = int(st["tried"]) + 1
        if res.get("reason") == "blocked_cf":
            st["cf"] = int(st["cf"]) + 1
        elif res.get("reason") == "campus_not_recognized":
            st["unrec"] = int(st["unrec"]) + 1
        if res["status"] == "rescued":
            files_saved += len(res.get("files") or [])
        counts[f"{res['status']}:{res.get('reason', '')}"] += 1

    routed = route_failures(state_dir, "B2") if do_route else {}
    return {
        "bucket": "B2", "pending": len(queue), "processed": processed,
        "files_saved": files_saved, "stopped_publishers": stopped_publishers,
        "counts": dict(counts), "routed": routed,
    }


def export_ego_packet(work_dir: Path, preset: dict[str, Any] | None = None, *, triage_filter: str = "default") -> dict[str, Any]:
    """Export B3 ego-browser human-in-the-loop packet (`queue.json` + `EGO_SUPP_BRIEF.md`)."""
    state_dir = work_dir / "_state"
    queue = next_queue(state_dir, "B3", triage_filter=triage_filter)
    pkt_dir = work_dir / "ego_packet"
    (pkt_dir / "downloads").mkdir(parents=True, exist_ok=True)
    ep = ((preset or {}).get("pacing") or {}).get("ego_browser_packet") or {}
    dmin, dmax = ep.get("delay_min_sec", 10), ep.get("delay_max_sec", 22)
    br_n, br_s = ep.get("breather_every", 18), ep.get("breather_sec", 180)
    items: list[dict[str, Any]] = []
    by_pub: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in queue:
        doi = norm_doi(e.get("doi"))
        pub = str(e.get("publisher") or "Other")
        hint_urls = list(dict.fromkeys([*(e.get("body_urls") or []), *(e.get("relation_urls") or [])]))
        item = {
            "uid": e["uid"], "group": e.get("group", ""), "number": e.get("number", ""),
            "doi": doi, "publisher": pub, "title": e.get("title", ""),
            "supp_likelihood": e.get("supp_likelihood", "UNKNOWN"),
            "direct_urls": direct_supplement_urls(doi, pub, hint_urls),
            "landing_url": e.get("publisher_url") or (f"https://doi.org/{doi}" if doi else ""),
        }
        items.append(item)
        by_pub[pub].append(item)

    write_json(pkt_dir / "queue.json", {"generated_at": utc_now(), "count": len(items), "items": items})
    lines = [f"- **{pub}**（{len(rows)} 篇）：示例 `{rows[0]['doi'] or rows[0]['uid']}`"
             for pub, rows in sorted(by_pub.items(), key=lambda kv: (-len(kv[1]), kv[0]))]
    brief = f"""# EGO_SUPP_BRIEF — Stage B3 人机协同补充材料派单包

- **生成时间**：{utc_now()}
- **待处理篇数**：{len(items)} 篇（清单：`{pkt_dir / 'queue.json'}`）
- **附件落盘目录**：`{pkt_dir / 'downloads'}/<uid>/<原文件名>`
- **回执文件**：`{pkt_dir / 'results.jsonl'}`（每行 JSON：`uid`, `status` [`rescued`/`no_supp`/`deferred`], `page_url` [公开 HTTPS URL], `files` [可选文件名列表], `html_evidence_path` [可选无附件页 HTML]）

## 1. 出版商分布
{chr(10).join(lines) if lines else '- 当前 B3 队列为空'}

## 2. 执行规范（柔和节流 + 人机协同，无硬性日上限）
1. 优先抓回 **Protocol / SAP + Supplementary Appendix / Data Supplement** 全部补充材料，切勿下载正文 PDF 或 COI 声明。
2. 单篇间隔 `{dmin}–{dmax}s`，每 {br_n} 篇休眠 `{br_s}s`，按出版商逐个推进；如 `direct_urls` 含 `/doi/suppl/` 优先直达。
3. 遇到学校登录、CARSI 认证或 Cloudflare/Turnstile 人机验证时，保留 `ego-browser` 标签页并暂停请用户手动完成（**严禁自动绕过验证码**）。
4. 完成后运行回流验真：`supp_stage_b.py --work-dir "{work_dir}" --ingest-ego "{pkt_dir}"`
"""
    (pkt_dir / "EGO_SUPP_BRIEF.md").write_text(brief, encoding="utf-8")
    return {"packet_dir": str(pkt_dir), "count": len(items), "by_publisher": {k: len(v) for k, v in by_pub.items()}}


def ingest_ego_packet(work_dir: Path, packet_dir: Path) -> dict[str, Any]:
    """Independently verify an `ego-browser` delivery packet and merge into `_state/` + `_staging/`."""
    state_dir = work_dir / "_state"
    objects_dir, evidence_dir = work_dir / "_staging" / "objects", work_dir / "_staging" / "evidence"
    master = load_master(state_dir)
    by_uid = {e["uid"]: e for e in master.get("entries", [])}
    rows_by_uid: dict[str, dict[str, Any]] = {}
    for row in read_jsonl(packet_dir / "results.jsonl"):
        key = row.get("uid")
        if key:
            rows_by_uid[str(key)] = row

    dl_root = packet_dir / "downloads"
    if dl_root.is_dir():
        for sub in sorted(dl_root.iterdir()):
            if sub.is_dir() and sub.name not in rows_by_uid and any(sub.iterdir()):
                rows_by_uid[sub.name] = {"uid": sub.name, "status": "rescued"}

    stats: Counter[str] = Counter()
    files_saved = 0
    for uid, row in rows_by_uid.items():
        entry = by_uid.get(uid)
        if not entry:
            stats["unknown_uid"] += 1
            continue
        doi = norm_doi(entry.get("doi"))
        body_sha = entry.get("pdf_sha256", "")
        matched = {k: entry[k] for k in ("doi", "pmid", "pmcid", "title") if entry.get(k)}
        raw_page = str(row.get("page_url") or entry.get("publisher_url") or (f"https://doi.org/{doi}" if doi else ""))
        pub_page = restore_public_url(raw_page, fallback_public_url=entry.get("publisher_url") or (f"https://doi.org/{doi}" if doi else ""))

        cand_paths: list[Path] = []
        sub_dir = dl_root / uid
        for fn in (row.get("files") or []):
            p = Path(fn)
            if not p.is_absolute():
                p = sub_dir / fn
            if p.is_file():
                cand_paths.append(p)
        if not cand_paths and sub_dir.is_dir():
            cand_paths = sorted(p for p in sub_dir.iterdir() if p.is_file())

        saved_files, refs, probes = [], [], []
        if cand_paths:
            ev_art = store_json_evidence(evidence_dir, {
                "source": "ego_browser_manual", "doi": doi, "article_url": pub_page,
                "attachments": [{"id": f"ego_{i}", "name": p.name, "url": pub_page} for i, p in enumerate(cand_paths, 1)],
            })
            for idx, fp in enumerate(cand_paths, 1):
                rec = _validate_and_store_file(fp.read_bytes(), fp.name, "application/octet-stream", body_sha, objects_dir)
                if not rec:
                    stats["rejected_file"] += 1
                    continue
                pid, rid = f"ego_pub_{idx}", f"ego_ref_{idx}"
                probes.append(make_probe(
                    probe_id=pid, channel="publisher", method="publisher_api", outcome="found",
                    facts={"matched": matched, "locator": rec["name"], "label": rec["name"]},
                    request_url=pub_page, final_url=pub_page, http_status=200, evidence=[ev_art],
                ))
                ref_obj: dict[str, Any] = {"id": rid, "channel": "publisher", "name": rec["name"], "probe_ids": [pid]}
                if pub_page:
                    ref_obj["page"] = pub_page
                refs.append(ref_obj)
                saved_files.append({"sha256": rec["sha256"], "bytes": rec["bytes"], "name": rec["name"],
                                    "probe_ids": [pid], "bindings": [{"ref_id": rid}]})
            if saved_files:
                _record_result(state_dir, entry, "B3",
                               {"status": "rescued", "reason": "ok", "probes": probes, "references": refs, "files": saved_files},
                               source="ego_browser")
                files_saved += len(saved_files)
                stats["rescued"] += 1
                continue

        # Optional verified no_supp from sanitized HTML evidence
        html_p = Path(row["html_evidence_path"]) if row.get("html_evidence_path") else None
        if html_p and not html_p.is_absolute():
            html_p = packet_dir / html_p
        if str(row.get("status", "")).lower() in ("no_supp", "confirmed_no_supp") and html_p and html_p.is_file():
            html_txt = html_p.read_text(encoding="utf-8", errors="replace")
            basis, m_id = _verify_html_identity(html_txt, entry)
            cov, _ = detect_explicit_no_supp(html_txt, doi) if (_count_unresolved_controls(html_txt) == 0 and basis) else ("", "")
            if basis and cov and pub_page:
                art = store_artifact(evidence_dir, _sanitize_campus_html(html_txt), "text/html")
                pr = make_probe(
                    probe_id="ego_pub_1", channel="publisher", method="publisher_html", outcome="miss",
                    facts={"matched": m_id, "identity_basis": basis, "surface": "publisher_article_fulltext",
                           "coverage": cov, "unresolved_controls": 0, "reference_count": 0},
                    request_url=pub_page, final_url=pub_page, http_status=200, evidence=[art],
                )
                _record_result(state_dir, entry, "B3",
                               {"status": "confirmed_no_supp", "reason": "confirmed_no_supp", "probes": [pr], "references": [], "files": []},
                               source="ego_browser")
                stats["confirmed_no_supp"] += 1
                continue

        _record_result(state_dir, entry, "B3", {
            "status": "deferred", "reason": "ego_incomplete", "references": [], "files": [],
            "probes": [make_probe(
                probe_id="ego_pub_1", channel="publisher", method="publisher_html", outcome="unknown",
                facts={}, request_url=pub_page, detail=str(row.get("note") or "ego-browser 回执未含有效附件或可验证阴性 HTML"),
            )],
        }, source="ego_browser")
        stats["deferred"] += 1

    route_failures(state_dir, "B3")
    return {"ingested": dict(stats), "files_saved": files_saved, "summary": summarize(state_dir)}


def _write_handoff_c(work_dir: Path, state_dir: Path, stage_b_stats: dict[str, Any]) -> Path:
    snap = summarize(state_dir)
    b = snap["buckets"]
    py_exe = preferred_python_exe(SCRIPTS_DIR.parent)
    repo_root = SCRIPTS_DIR.parent
    out_root = work_dir / "deliver_final"
    md = f"""# HANDOFF_SUPP_TO_STAGE_C — 阶段 B 封箱交接单

- **生成时间**：{utc_now()}
- **工作目录**：`{work_dir}`
- **状态账本**：`{state_dir}`
- **建议交付目录**：`{out_root}`
- **Python 解释器**：`{py_exe}`

## 1. 当前总体状态（唯一规范题录）

| 指标 / 桶 | 篇数 |
|---|---:|
| 唯一规范题录（原始总行 {snap['total_rows']}） | {snap['canonical_unique']} |
| 已取回附件（`RESCUED`） | {snap['rescued_papers']} |
| 已确认无附件（`TERM:confirmed_no_supp`） | {b.get('TERM:confirmed_no_supp', 0)} |
| 历史已完成跳过（`TERM:prior_completed`） | {b.get('TERM:prior_completed', 0)} |
| `B1` 剩余（Elsevier API + CDN） | {b.get('B1', 0)} |
| `B2` 剩余（校园 / EasyConnect 直连） | {b.get('B2', 0)} |
| `B3` 剩余（`ego-browser` 协同） | {b.get('B3', 0)} |
| `A3` 无 DOI 终态（`TERM:manual_no_doi`） | {b.get('TERM:manual_no_doi', 0)} |

阶段 B 执行摘要：`{json.dumps(stage_b_stats, ensure_ascii=False)}`

## 2. 下一步（阶段 C · 纯本地离线输出 4 件套与四等式验收）
```powershell
& "{py_exe}" "{repo_root / 'scripts' / 'supp_deliver.py'}" --work-dir "{work_dir}" --out-dir "{out_root}"
& "{py_exe}" "{repo_root / 'scripts' / 'supp_deliver.py'}" --verify-only "{out_root}" --work-dir "{work_dir}"
```
"""
    out = work_dir / "HANDOFF_SUPP_TO_STAGE_C.md"
    out.write_text(md, encoding="utf-8")
    return out


def _load_elsevier_creds() -> tuple[str, str]:
    try:
        from scansci_pdf.config import load_config
        cfg = load_config()
        return str(cfg.get("elsevier_api_key") or "").strip(), str(cfg.get("elsevier_insttoken") or "").strip()
    except Exception:
        return "", ""


def run_stage_b(
    work_dir: str,
    *,
    mode: str = "campus",
    preset_path: str = "",
    triage_filter: str = "default",
    skip_b1: bool = False,
    skip_b2: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    wdir = Path(work_dir).expanduser().resolve()
    state_dir = wdir / "_state"
    preset = load_local_preset(preset_path)
    if dry_run:
        return {
            "dry_run": True, "mode": mode, "triage_filter": triage_filter, "preset_loaded": bool(preset),
            "queues": {b: len(next_queue(state_dir, b, triage_filter=triage_filter)) for b in ("B1", "B2", "B3")},
            "summary": summarize(state_dir),
        }

    sess = build_campus_session()
    api_key, insttoken = _load_elsevier_creds()
    b1p = (preset.get("pacing") or {}).get("b1_elsevier") or {}
    stats: dict[str, Any] = {}

    if not skip_b1:
        if mode == "cdn_only":
            stats["B1"] = run_elsevier_cdn(wdir, sess, api_key=api_key, insttoken=insttoken, triage_filter=triage_filter)
        elif api_key:
            stats["B1"] = run_elsevier_b1(
                wdir, sess, api_key=api_key, insttoken=insttoken,
                delay_min=float(b1p.get("delay_min_sec", 4.0)),
                delay_max=float(b1p.get("delay_max_sec", 8.0)),
                breather_every=int(b1p.get("breather_every", 30)),
                breather_sec=int(b1p.get("breather_sec", 150)),
                cdn_fallback=True, triage_filter=triage_filter,
            )
        else:
            stats["B1"] = {"skipped": "missing_elsevier_api_key"}

    if not skip_b2 and mode == "campus":
        stats["B2"] = run_campus_b2(wdir, sess, preset=preset, triage_filter=triage_filter)

    stats["B3_EXPORT"] = export_ego_packet(wdir, preset=preset, triage_filter=triage_filter)
    handoff = _write_handoff_c(wdir, state_dir, stats)
    return {"stage_b": stats, "summary": summarize(state_dir), "handoff_c": str(handoff)}


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage B Campus/EasyConnect supplementary batch runner (B1 -> B2 -> B3).")
    ap.add_argument("--work-dir", required=True, help="Independent work directory containing _state/")
    ap.add_argument("--mode", default="campus", choices=("campus", "cdn_only"))
    ap.add_argument("--preset", default="", help="Optional local school preset JSON")
    ap.add_argument("--triage-filter", default="default", choices=VALID_FILTERS, help="Likelihood filter (default skips UNLIKELY)")
    ap.add_argument("--skip-b1", action="store_true")
    ap.add_argument("--skip-b2", action="store_true")
    ap.add_argument("--export-ego", action="store_true", help="Only export B3 ego-browser packet")
    ap.add_argument("--ingest-ego", default="", help="Verify & ingest completed ego-browser packet dir")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    wdir = Path(args.work_dir).expanduser().resolve()
    preset = load_local_preset(args.preset)
    if args.ingest_ego:
        out = ingest_ego_packet(wdir, Path(args.ingest_ego).expanduser().resolve())
    elif args.export_ego:
        out = export_ego_packet(wdir, preset=preset, triage_filter=args.triage_filter)
    else:
        out = run_stage_b(args.work_dir, mode=args.mode, preset_path=args.preset,
                          triage_filter=args.triage_filter, skip_b1=args.skip_b1, skip_b2=args.skip_b2, dry_run=args.dry_run)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
