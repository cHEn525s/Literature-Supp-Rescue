"""Stage C pure-offline LR-style 4-deliverable packager & 4-equation reconciler for Literature-Supp-Rescue.

Outputs per input group under an independent `--out-dir` (NEVER modifies original inputs):
  1. 补充材料/{3-digit-num}-{DOI_or_cite_key}/<original_filename>
  2. 补充材料下载情况.xlsx (sheet `补充材料清单` + sheet `抓取日志`; preserves prior completed rows)
  3. Residual pending input file (.bib verbatim raw-block filter, or .xlsx/.csv/.tsv same headers)
  4. 下载日志.jsonl (chronological per-group attempt log enriched with row number, rel_dir & SHA-256)
Plus root `final_reconciliation.csv` (UTF-8 BOM) and `--verify-only` 4-equation offline audit.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
import sys
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from input_reader import _load_table_rows, _map_headers
from supp_common import norm_doi, norm_title, read_json, read_jsonl, safe_filename_part, split_bib_blocks

ALLOWED_SUPP_EXTS = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".txt", ".csv", ".tsv", ".rtf", ".zip", ".png", ".jpg", ".jpeg",
    ".tif", ".tiff", ".mp4", ".mov",
})
_REJECT_NAME_RE = re.compile(
    r"(?i)(?:disclosures?\.pdf|icmje|conflict[-_\s]?of[-_\s]?interest|coi[-_\s]?form|"
    r"author[-_\s]?disclosures?|visual[-_]?abstract)"
)
_UNKNOWN_REASONS = frozenset({
    "blocked_cf", "campus_not_recognized", "cdn_miss", "epmc_unavailable",
    "ego_incomplete", "epmc_no_supp", "epmc_partial", "paywall",
})
_SHEET_HEADERS = [
    "序号", "UID", "引用键", "题名", "作者", "期刊", "年份", "文献类型",
    "DOI", "DOI来源", "PMID", "PMCID", "出版商", "预判档位", "预判依据",
    "正文线索", "状态", "附件数量", "附件文件名清单", "相对目录路径",
    "来源通道", "当前桶", "未取得原因或说明",
]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _fmt_num(raw: Any, fallback: int) -> str:
    digits = re.sub(r"\D+", "", str(raw or ""))
    return f"{int(digits):03d}" if digits else f"{fallback:03d}"


def _folder_name(entry: dict[str, Any], row_pos: int) -> str:
    num = _fmt_num(entry.get("number"), row_pos)
    ident = entry.get("doi") or entry.get("cite_key") or entry["uid"]
    return f"{num}-{safe_filename_part(ident)[:120]}"


def _is_valid_staged_file(obj_path: Path, name: str, expected_sha: str, body_sha: str) -> bool:
    if not obj_path.is_file() or obj_path.is_symlink():
        return False
    ext = Path(name or "").suffix.lower()
    if ext not in ALLOWED_SUPP_EXTS or _REJECT_NAME_RE.search(name or ""):
        return False
    if obj_path.stat().st_size <= 0:
        return False
    actual = _sha256_file(obj_path)
    if expected_sha and actual != expected_sha:
        return False
    if body_sha and actual == body_sha:
        return False
    if ext == ".zip":
        try:
            with zipfile.ZipFile(obj_path, "r") as zf:
                if not zf.namelist() or zf.testzip() is not None:
                    return False
        except Exception:
            return False
    return True


def _collect_rescued(state_dir: Path, objects_dir: Path, body_sha_by_canon: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Aggregate unique verified staged attachments keyed by canonical uid."""
    out: dict[str, dict[str, Any]] = {}
    for row in read_jsonl(state_dir / "supp_rescued.jsonl"):
        uid = str(row.get("uid") or "")
        if not uid:
            continue
        bkt = str(row.get("bucket") or "")
        src = str(row.get("source") or "")
        ch_lbl = f"{bkt}:{src}" if (bkt and src) else (bkt or src)
        slot = out.setdefault(uid, {"files": [], "seen_sha": set(), "channels": []})
        bsha = body_sha_by_canon.get(uid, "")
        for f in (row.get("files") or []):
            sha = str(f.get("sha256") or "")
            name = Path(str(f.get("name") or f"{sha[:12]}.bin")).name
            if not sha or sha in slot["seen_sha"]:
                continue
            obj_p = objects_dir / sha
            if _is_valid_staged_file(obj_p, name, sha, bsha):
                slot["seen_sha"].add(sha)
                slot["files"].append({"sha256": sha, "name": safe_filename_part(name) or f"{sha[:12]}.bin", "obj_path": obj_p})
        if slot["files"] and ch_lbl and ch_lbl not in slot["channels"]:
            slot["channels"].append(ch_lbl)
    return {k: v for k, v in out.items() if v["files"]}


def _body_clue_label(entry: dict[str, Any]) -> str:
    st = (entry.get("body") or {}).get("state", "unknown")
    src = (entry.get("body") or {}).get("source", "none")
    if st == "found":
        clues = ", ".join((entry.get("body_clues") or [])[:3])
        tag = "XML线索" if src == "pmc_xml" else "有"
        return f"{tag}: {clues}" if clues else tag
    if st == "miss":
        return "无(XML)" if src == "pmc_xml" else "无"
    return "未扫"


def _resolve_status(
    entry: dict[str, Any],
    rescued_info: dict[str, Any] | None,
    attempts: list[dict[str, Any]],
) -> tuple[str, str]:
    """Return (status_label, note_text); keeps pre-triage skip strictly separate from confirmed_no_supp."""
    if entry.get("prior_completed") and not rescued_info:
        return str(entry["prior_completed"]), "沿用历史已完成状态"
    if rescued_info and rescued_info["files"]:
        return "已取得", f"共 {len(rescued_info['files'])} 份附件"
    if entry.get("terminal") and entry.get("terminal_reason") == "confirmed_no_supp":
        return "确认无附件", "页面显式声明无补充材料或空 JSON-LD"
    if not attempts:
        lh = str(entry.get("supp_likelihood") or "UNKNOWN").upper()
        basis = entry.get("likelihood_basis") or ""
        if lh == "UNLIKELY":
            return "预判无附件(未抓)", f"Stage 0 预判跳过 ({basis})"
        if entry.get("terminal_reason") == "manual_no_doi":
            return "失败", "缺少 DOI 与出版商链接 (manual_no_doi)"
        return "线索不足(未抓)", f"尚未尝试抓取 ({basis or lh})"
    last = attempts[-1]
    st = str(last.get("status") or "")
    rsn = str(last.get("reason") or "")
    if st == "deferred":
        return "暂缓(deferred)", f"{last.get('bucket', '')}:{rsn or 'deferred'}"
    if rsn in _UNKNOWN_REASONS:
        return "待核查(unknown)", f"{last.get('bucket', '')}:{rsn}"
    return "失败", f"{last.get('bucket', '')}:{rsn or st or 'failed'}"


def _load_prior_display(xlsx_path: Path) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    by_doi: dict[str, dict[str, str]] = {}
    by_title: dict[str, dict[str, str]] = {}
    if not xlsx_path.is_file():
        return by_doi, by_title
    headers, rows = _load_table_rows(xlsx_path)
    col_map, is_supp = _map_headers(headers)
    if not is_supp:
        return by_doi, by_title
    idx_by_name = {h.strip(): i for i, h in enumerate(headers)}
    keep = ("状态", "附件数量", "附件文件名清单", "相对目录路径", "来源通道", "未取得原因或说明")
    for row in rows:
        snap = {k: (str(row[idx_by_name[k]]) if k in idx_by_name and idx_by_name[k] < len(row) and row[idx_by_name[k]] is not None else "") for k in keep}
        di, ti = col_map.get("doi"), col_map.get("title")
        d = norm_doi(row[di]) if di is not None and di < len(row) else ""
        t = norm_title(row[ti]) if ti is not None and ti < len(row) else ""
        if d:
            by_doi[d] = snap
        if t:
            by_title[t] = snap
    return by_doi, by_title


def _copy_group_files(dst_dir: Path, files: list[dict[str, Any]]) -> list[str]:
    dst_dir.mkdir(parents=True, exist_ok=True)
    used: dict[str, int] = {}
    written: list[str] = []
    for f in files:
        raw_name = f["name"]
        stem, suf = Path(raw_name).stem, Path(raw_name).suffix
        key = raw_name.lower()
        cnt = used.get(key, 0) + 1
        used[key] = cnt
        final_name = raw_name if cnt == 1 else f"{stem}_{cnt}{suf}"
        shutil.copy2(f["obj_path"], dst_dir / final_name)
        written.append(final_name)
    return written


def _write_group_xlsx(out_xlsx: Path, sheet_rows: list[list[Any]], log_rows: list[list[Any]]) -> None:
    import openpyxl
    from openpyxl.styles import Font, PatternFill

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "补充材料清单"
    ws.append(_SHEET_HEADERS)
    hdr_fill = PatternFill("solid", fgColor="1F4E78")
    hdr_font = Font(bold=True, color="FFFFFF")
    for cell in ws[1]:
        cell.fill = hdr_fill
        cell.font = hdr_font
    for r in sheet_rows:
        ws.append(r)
    ws.freeze_panes = "A2"

    ws_log = wb.create_sheet("抓取日志")
    ws_log.append(["时间", "序号", "UID", "DOI", "桶", "来源", "状态", "原因", "文件数"])
    for cell in ws_log[1]:
        cell.fill = hdr_fill
        cell.font = hdr_font
    for lr in log_rows:
        ws_log.append(lr)
    ws_log.freeze_panes = "A2"
    wb.save(str(out_xlsx))


def _write_residual(src_path: Path, src_fmt: str, grp_dir: Path, keep_indices: set[int], new_done: int) -> Path:
    stem = src_path.stem
    rem = len(keep_indices)
    if src_fmt == "bib":
        out_p = grp_dir / f"{stem}-{new_done}-{rem}.bib"
        preamble, blocks = split_bib_blocks(src_path.read_text(encoding="utf-8-sig"))
        kept = [blk for i, (_, blk) in enumerate(blocks, 1) if i in keep_indices]
        text = (preamble if kept and preamble else "") + "".join(kept)
        out_p.write_text(text, encoding="utf-8", newline="\n")
        return out_p
    headers, rows = _load_table_rows(src_path)
    kept_rows = [r for i, r in enumerate(rows, 1) if i in keep_indices]
    if src_fmt in ("csv", "tsv"):
        delim = "\t" if src_fmt == "tsv" else ","
        out_p = grp_dir / f"{stem}-{new_done}-{rem}.{src_fmt}"
        with out_p.open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.writer(fh, delimiter=delim)
            w.writerow(headers)
            w.writerows(kept_rows)
        return out_p
    import openpyxl

    out_p = grp_dir / f"{stem}-{new_done}-{rem}.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(headers)
    for r in kept_rows:
        ws.append(r)
    wb.save(str(out_p))
    return out_p


def deliver_supplements(work_dir: str | Path, out_dir: str | Path = "") -> dict[str, Any]:
    """Generate LR-style 4-deliverable folders per input group plus root final_reconciliation.csv."""
    wdir = Path(work_dir).expanduser().resolve()
    state_dir = wdir / "_state"
    objects_dir = wdir / "_staging" / "objects"
    odir = Path(out_dir).expanduser().resolve() if out_dir else (wdir / "deliver_final")
    odir.mkdir(parents=True, exist_ok=True)

    master = read_json(state_dir / "supp_master.json")
    manifest = read_json(state_dir / "manifest.json")
    entries = master.get("entries", [])
    body_sha_by_canon = {e["uid"]: e.get("pdf_sha256", "") for e in entries if e["uid"] == (e.get("canonical_uid") or e["uid"]) and e.get("pdf_sha256")}
    rescued_map = _collect_rescued(state_dir, objects_dir, body_sha_by_canon)

    attempts_by_canon: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in read_jsonl(state_dir / "supp_attempts.jsonl"):
        if ev.get("uid"):
            attempts_by_canon[str(ev["uid"])].append(ev)

    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in entries:
        by_source[str(e.get("source_path") or "")].append(e)

    recon_rows: list[dict[str, Any]] = []
    for mf in manifest:
        src_path = Path(mf["source_path"])
        src_fmt = str(mf.get("source_format") or src_path.suffix.lstrip(".")).lower()
        grp_dir = odir / safe_filename_part(mf.get("uid_prefix") or mf.get("group") or src_path.stem)
        supp_root = grp_dir / "补充材料"
        if supp_root.exists():
            shutil.rmtree(supp_root)
        supp_root.mkdir(parents=True, exist_ok=True)
        for old_res in grp_dir.glob(f"{src_path.stem}-*-*.{src_fmt}"):
            old_res.unlink(missing_ok=True)

        prior_src = Path(mf["companion_xlsx"]) if mf.get("companion_xlsx") else (src_path if src_fmt == "xlsx" else Path())
        p_doi, p_title = _load_prior_display(prior_src) if prior_src and prior_src.is_file() else ({}, {})

        grp_entries = sorted(by_source.get(str(src_path), []), key=lambda x: int(x.get("row_index") or 0))
        sheet_rows: list[list[Any]] = []
        log_rows: list[list[Any]] = []
        jsonl_lines: list[str] = []
        keep_indices: set[int] = set()
        counts = {"prior_completed": 0, "new_rescued": 0, "new_confirmed_no_supp": 0, "remaining": 0, "unlikely_skipped": 0, "files_copied": 0}

        for pos, e in enumerate(grp_entries, 1):
            uid = e["uid"]
            canon = e.get("canonical_uid") or uid
            r_info = rescued_map.get(canon)
            atts = attempts_by_canon.get(canon, [])
            is_prior = bool(e.get("prior_completed") and not r_info)
            status, note = _resolve_status(e, r_info, atts)
            num_str = _fmt_num(e.get("number"), pos)
            fnames: list[str] = []
            rel_dir = ""
            channels = ", ".join(r_info["channels"]) if r_info else ""
            if is_prior:
                counts["prior_completed"] += 1
                ps = p_doi.get(e.get("doi") or "") or p_title.get(norm_title(e.get("title"))) or {}
                f_cnt: Any = ps.get("附件数量", "")
                f_list = ps.get("附件文件名清单", "")
                rel_dir = ps.get("相对目录路径", "")
                prev_ch = ps.get("来源通道", "").strip()
                channels = f"历史已完成({prev_ch})" if (prev_ch and not prev_ch.startswith("历史已完成")) else (prev_ch or "历史已完成")
                note = ps.get("未取得原因或说明", "") or note
            elif status == "已取得" and r_info:
                counts["new_rescued"] += 1
                sub_name = _folder_name(e, pos)
                fnames = _copy_group_files(supp_root / sub_name, r_info["files"])
                counts["files_copied"] += len(fnames)
                f_cnt, f_list, rel_dir = len(fnames), "; ".join(fnames), f"补充材料/{sub_name}"
            elif status == "确认无附件":
                counts["new_confirmed_no_supp"] += 1
                f_cnt, f_list = 0, ""
            else:
                counts["remaining"] += 1
                if status == "预判无附件(未抓)":
                    counts["unlikely_skipped"] += 1
                keep_indices.add(int(e.get("row_index") or pos))
                f_cnt, f_list = 0, ""

            sheet_rows.append([
                num_str, uid, e.get("cite_key", ""), e.get("title", ""), e.get("author", ""),
                e.get("journal", ""), e.get("year", ""), e.get("pub_type", ""),
                e.get("doi", ""), e.get("doi_source", ""), e.get("pmid", ""), e.get("pmcid", ""),
                e.get("publisher", ""), e.get("supp_likelihood", ""), e.get("likelihood_basis", ""),
                _body_clue_label(e), status, f_cnt, f_list, rel_dir,
                channels, e.get("current_bucket", ""), note,
            ])
            shas = [f["sha256"] for f in (r_info["files"] if r_info else [])]
            for ev in atts:
                log_rows.append([ev.get("at", ""), num_str, uid, e.get("doi", ""), ev.get("bucket", ""),
                                 ev.get("source", ""), ev.get("status", ""), ev.get("reason", ""), ev.get("files_count", 0)])
                jsonl_lines.append(json.dumps({**ev, "number": num_str, "uid": uid, "canonical_uid": canon,
                                               "rel_dir": rel_dir, "rescued_sha256": shas}, ensure_ascii=False))

        _write_group_xlsx(grp_dir / "补充材料下载情况.xlsx", sheet_rows, log_rows)
        new_done = counts["new_rescued"] + counts["new_confirmed_no_supp"]
        res_path = _write_residual(src_path, src_fmt, grp_dir, keep_indices, new_done) if src_path.is_file() else Path()
        (grp_dir / "下载日志.jsonl").write_text(("\n".join(jsonl_lines) + "\n") if jsonl_lines else "", encoding="utf-8", newline="\n")
        recon_rows.append({
            "group_dir": grp_dir.name, "source_path": str(src_path), "source_format": src_fmt,
            "input_count": len(grp_entries), **counts, "residual_file": res_path.name if res_path else "",
        })

    audit = verify_delivery(odir, wdir, write_csv=True, base_rows=recon_rows)
    return audit


def verify_delivery(
    out_dir: str | Path,
    work_dir: str | Path,
    *,
    write_csv: bool = False,
    base_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Independently audit delivered 4-piece folders against `_state/` using 4 hard equations."""
    odir = Path(out_dir).expanduser().resolve()
    state_dir = Path(work_dir).expanduser().resolve() / "_state"
    manifest = read_json(state_dir / "manifest.json")
    master_entries = read_json(state_dir / "supp_master.json").get("entries", [])
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in master_entries:
        by_source[str(e.get("source_path") or "")].append(e)

    results: list[dict[str, Any]] = []
    all_pass = True
    for i, mf in enumerate(manifest):
        src_path = Path(mf["source_path"])
        src_fmt = str(mf.get("source_format") or src_path.suffix.lstrip(".")).lower()
        grp_dir = odir / safe_filename_part(mf.get("uid_prefix") or mf.get("group") or src_path.stem)
        xlsx_p = grp_dir / "补充材料下载情况.xlsx"
        log_p = grp_dir / "下载日志.jsonl"
        supp_root = grp_dir / "补充材料"
        errors: list[str] = []

        grp_entries = by_source.get(str(src_path), [])
        input_n = len(grp_entries)
        sheet_rows: list[list[Any]] = []
        if xlsx_p.is_file():
            hdrs, sheet_rows = _load_table_rows(xlsx_p)
            hidx = {h: j for j, h in enumerate(hdrs)}
        else:
            hidx = {}
            errors.append("missing 补充材料下载情况.xlsx")
        if not log_p.is_file():
            errors.append("missing 下载日志.jsonl")

        def _sc(row: list[Any], col: str) -> str:
            j = hidx.get(col)
            return str(row[j] if j is not None and j < len(row) and row[j] is not None else "").strip()

        new_resc, new_none, rem_n, prior_cnt, unlikely_n, expected_files = 0, 0, 0, 0, 0, 0
        completed_keys: set[str] = set()
        expected_dirs: set[Path] = set()
        eq2_ok = supp_root.is_dir()
        for row in sheet_rows:
            st = _sc(row, "状态")
            ch = _sc(row, "来源通道")
            ck = _sc(row, "引用键")
            if ch.startswith("历史已完成") and st in ("已取得", "确认无附件"):
                prior_cnt += 1
                completed_keys.add(ck)
            elif st == "已取得":
                new_resc += 1
                completed_keys.add(ck)
                rel = _sc(row, "相对目录路径")
                cnt = int(_sc(row, "附件数量") or 0)
                expected_files += cnt
                sub_p = grp_dir / rel if rel else Path()
                if not rel or not sub_p.is_dir():
                    eq2_ok = False
                    errors.append(f"missing folder {rel}")
                    continue
                expected_dirs.add(sub_p.resolve())
                disk_files = [f for f in sub_p.iterdir() if f.is_file() and not f.is_symlink()]
                if len(disk_files) != cnt or cnt <= 0:
                    eq2_ok = False
                    errors.append(f"file count mismatch in {rel}: disk={len(disk_files)} excel={cnt}")
                for df in disk_files:
                    if df.suffix.lower() not in ALLOWED_SUPP_EXTS or df.stat().st_size <= 0:
                        eq2_ok = False
                        errors.append(f"invalid file {df.name}")
                    if df.suffix.lower() == ".zip":
                        try:
                            with zipfile.ZipFile(df, "r") as zf:
                                if not zf.namelist() or zf.testzip() is not None:
                                    eq2_ok = False
                                    errors.append(f"corrupt zip {df.name}")
                        except Exception:
                            eq2_ok = False
                            errors.append(f"unreadable zip {df.name}")
            elif st == "确认无附件":
                new_none += 1
                completed_keys.add(ck)
            else:
                rem_n += 1
                if st == "预判无附件(未抓)":
                    unlikely_n += 1

        if supp_root.is_dir():
            actual_files = [f for f in supp_root.rglob("*") if f.is_file() and not f.is_symlink()]
            if len(actual_files) != expected_files:
                eq2_ok = False
                errors.append(f"total staged files mismatch: disk={len(actual_files)} excel={expected_files}")

        new_done = new_resc + new_none
        res_p = grp_dir / f"{src_path.stem}-{new_done}-{rem_n}.{src_fmt}"
        eq3_ok = res_p.is_file()
        if eq3_ok:
            if src_fmt == "bib":
                _, blocks = split_bib_blocks(res_p.read_text(encoding="utf-8-sig"))
                r_keys = [k for k, _ in blocks]
                all_keys = [_sc(r, "引用键") for r in sheet_rows]
                if len(blocks) != rem_n:
                    eq3_ok = False
                    errors.append(f"residual bib count={len(blocks)} expected={rem_n}")
                if len(set(all_keys)) == len(all_keys) and (set(r_keys) & completed_keys):
                    eq3_ok = False
                    errors.append("residual bib overlaps completed entries")
            else:
                _, r_rows = _load_table_rows(res_p)
                if len(r_rows) != rem_n:
                    eq3_ok = False
                    errors.append(f"residual {src_fmt} count={len(r_rows)} expected={rem_n}")
        else:
            errors.append(f"missing residual file {res_p.name}")

        active_in = input_n - prior_cnt
        eq1_ok = (new_resc + new_none + rem_n == active_in)
        eq4_ok = (prior_cnt + new_resc + new_none + rem_n == input_n) and (len(sheet_rows) == input_n)
        g_pass = eq1_ok and eq2_ok and eq3_ok and eq4_ok and not errors
        all_pass = all_pass and g_pass
        results.append({
            "group_dir": grp_dir.name, "input_count": input_n, "prior_completed": prior_cnt,
            "new_rescued": new_resc, "new_confirmed_no_supp": new_none, "remaining": rem_n,
            "unlikely_skipped": unlikely_n, "files_on_disk": expected_files,
            "residual_file": res_p.name, "eq1_pass": eq1_ok, "eq2_pass": eq2_ok,
            "eq3_pass": eq3_ok, "eq4_pass": eq4_ok, "group_pass": g_pass, "errors": "; ".join(errors),
        })

    csv_path = odir / "final_reconciliation.csv"
    if write_csv and results:
        with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(results[0].keys()))
            w.writeheader()
            w.writerows(results)
    return {"all_pass": all_pass, "out_dir": str(odir), "reconciliation_csv": str(csv_path), "groups": results}


def main() -> None:
    ap = argparse.ArgumentParser(description="Stage C pure-offline 4-deliverable packager & 4-equation verifier.")
    ap.add_argument("--work-dir", required=True, help="Work directory containing _state/ and _staging/")
    ap.add_argument("--out-dir", default="", help="Independent delivery output directory (default: <work-dir>/deliver_final)")
    ap.add_argument("--verify-only", default="", help="Independently verify an existing delivery directory without writing files")
    args = ap.parse_args()
    out = verify_delivery(args.verify_only, args.work_dir) if args.verify_only else deliver_supplements(args.work_dir, args.out_dir)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if not out["all_pass"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
