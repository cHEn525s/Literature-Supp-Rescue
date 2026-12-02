"""Offline unit tests for Phase 5 (Stage C handoff-v1 packager & 4-equation validator)."""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from body_clues import compute_text_digest
from evidence_store import make_probe, sha256_bytes, store_artifact, store_json_evidence
from supp_common import append_jsonl, write_json
from supp_deliver import deliver_handoff_package, validate_handoff_package

SAMPLE_PDF = b"%PDF-1.4\n" + (b"abcdef0123456789" * 700) + b"\n%%EOF\n"
SAMPLE_XML = b"<article><article-id pub-id-type='doi'>10.1016/test.1</article-id><supplementary-material xlink:href='mmc1.pdf'/></article>"


class TestPhase5Deliver(unittest.TestCase):
    def test_frozen_text_digest_format(self) -> None:
        pages = [(2, "Page two."), (1, "Page one.")]
        expected = hashlib.sha256(
            f"1\t{hashlib.sha256(b'Page one.').hexdigest()}\n2\t{hashlib.sha256(b'Page two.').hexdigest()}\n".encode("utf-8")
        ).hexdigest()
        self.assertEqual(compute_text_digest(pages), expected)

    def test_deliver_upgrades_pmc_s3_and_audits_misses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w = Path(td)
            st, obj_d, ev_d = w / "_state", w / "_staging" / "objects", w / "_staging" / "evidence"
            write_json(st / "supp_master.json", {
                "ls_project_id": "prj_test_001", "scope": "include",
                "entries": [
                    {"source_id": "s_pmc", "doi": "10.1016/test.1", "pmcid": "PMC12345", "title": "PMC Trial"},
                    {"source_id": "s_silent", "doi": "10.1007/silent.1", "title": "Silent Page"},
                    {"source_id": "s_explicit", "doi": "10.1007/explicit.1", "title": "Explicit None Page"},
                ],
            })
            pdf_art = store_artifact(obj_d, SAMPLE_PDF, "application/pdf")
            xml_art = store_artifact(ev_d, SAMPLE_XML, "application/xml")
            s3_json = store_json_evidence(ev_d, {"pmcid": "PMC12345", "urls": ["https://pmc-oa-opendata.s3.amazonaws.com/PMC12345.1/mmc1.pdf"]})
            silent_html = store_artifact(ev_d, b"<html><head><meta name='citation_doi' content='10.1007/silent.1'></head><body><p>Text only</p></body></html>", "text/html")
            explicit_html = store_artifact(ev_d, b"<html><head><meta name='citation_doi' content='10.1007/explicit.1'></head><body><section id='supplementary-material'><h2>Supplementary</h2><p>None.</p></section></body></html>", "text/html")

            # 1. PMC S3 non-ZIP -> should be upgraded to per-ref epmc_xml found!
            append_jsonl(st / "supp_evidence_log.jsonl", {
                "source_id": "s_pmc", "bucket": "SA1_EPMC_ZIP",
                "probes": [
                    make_probe(probe_id="epmc_xml_1", channel="epmc", method="epmc_xml", outcome="found",
                               facts={"matched": {"doi": "10.1016/test.1", "pmcid": "PMC12345"}, "locator": "pmc_xml:PMC12345", "label": "1 refs"},
                               request_url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pmc&id=PMC12345&retmode=xml",
                               http_status=200, evidence=[xml_art]),
                    make_probe(probe_id="epmc_pkg_1", channel="epmc", method="epmc_package", outcome="found",
                               facts={"matched": {"doi": "10.1016/test.1"}, "locator": "pmc_s3", "label": "S3"},
                               request_url="https://pmc-oa-opendata.s3.amazonaws.com/PMC12345.1/mmc1.pdf",
                               http_status=200, evidence=[s3_json]),
                ],
                "references": [{"id": "epmc_ref_1", "channel": "epmc", "name": "mmc1.pdf", "label": "Appendix",
                                "page": "https://pmc.ncbi.nlm.nih.gov/articles/PMC12345/", "probe_ids": ["epmc_xml_1"]}],
                "files": [{"sha256": pdf_art["sha256"], "bytes": pdf_art["bytes"], "name": "mmc1.pdf",
                           "probe_ids": ["epmc_pkg_1"], "bindings": [{"ref_id": "epmc_ref_1"}]}],
            })
            # 2. Silent publisher_html miss -> downgraded to unknown (excluded in ready_only!)
            append_jsonl(st / "supp_evidence_log.jsonl", {
                "source_id": "s_silent", "bucket": "SA2_OPEN_DIRECT",
                "probes": [make_probe(
                    probe_id="pub_html_1", channel="publisher", method="publisher_html", outcome="miss",
                    facts={"matched": {"doi": "10.1007/silent.1"}, "identity_basis": "doi",
                           "surface": "publisher_article_fulltext", "coverage": "complete_attachment_inventory",
                           "unresolved_controls": 0, "reference_count": 0},
                    request_url="https://link.springer.com/article/10.1007/silent.1", http_status=200, evidence=[silent_html],
                )], "references": [], "files": [],
            })
            # 3. Explicit publisher_html miss -> preserved as miss!
            append_jsonl(st / "supp_evidence_log.jsonl", {
                "source_id": "s_explicit", "bucket": "SA2_OPEN_DIRECT",
                "probes": [make_probe(
                    probe_id="pub_html_1", channel="publisher", method="publisher_html", outcome="miss",
                    facts={"matched": {"doi": "10.1007/explicit.1"}, "identity_basis": "doi",
                           "surface": "publisher_article_fulltext", "coverage": "complete_attachment_inventory",
                           "unresolved_controls": 0, "reference_count": 0},
                    request_url="https://link.springer.com/article/10.1007/explicit.1", http_status=200, evidence=[explicit_html],
                )], "references": [], "files": [],
            })

            res = deliver_handoff_package(str(w), mode="ready_only")
            self.assertTrue(res["validation"]["ok"], res["validation"]["errors"])
            self.assertEqual(res["validation"]["stats"]["rows"], 2)  # s_pmc + s_explicit; s_silent skipped!
            self.assertEqual(res["skipped_unready"], 1)

            pkg = Path(res["package_dir"])
            rows = [json.loads(ln) for ln in (pkg / "逐条结果.jsonl").read_text(encoding="utf-8").splitlines()]
            pmc_row = next(r for r in rows if r["source_id"] == "s_pmc")
            self.assertEqual([p["method"] for p in pmc_row["probes"]], ["epmc_xml"])
            self.assertEqual(pmc_row["probes"][0]["facts"]["locator"], "mmc1.pdf")
            self.assertEqual(pmc_row["files"][0]["probe_ids"], [pmc_row["probes"][0]["id"]])
            exp_row = next(r for r in rows if r["source_id"] == "s_explicit")
            self.assertEqual(exp_row["channels"]["publisher"]["state"], "miss")
            self.assertEqual(exp_row["probes"][0]["facts"]["coverage"], "explicit_none")


    def test_validator_catches_tampering_orphans_and_bad_zip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w = Path(td)
            st, obj_d, ev_d = w / "_state", w / "_staging" / "objects", w / "_staging" / "evidence"
            write_json(st / "supp_master.json", {
                "ls_project_id": "prj_zip_002", "scope": "include_pending",
                "entries": [{"source_id": "z1", "doi": "10.1016/zip.1", "pmcid": "PMC999", "title": "ZIP Trial"}],
            })
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("sub/protocol.pdf", SAMPLE_PDF)
            zip_bytes = buf.getvalue()
            zip_art = store_artifact(obj_d, zip_bytes, "application/zip")
            zip_ev = store_artifact(ev_d, zip_bytes, "application/zip")
            xml_art = store_artifact(ev_d, SAMPLE_XML, "application/xml")
            append_jsonl(st / "supp_evidence_log.jsonl", {
                "source_id": "z1", "bucket": "SA1_EPMC_ZIP",
                "probes": [make_probe(
                    probe_id="p_zip", channel="epmc", method="epmc_package", outcome="found",
                    facts={"matched": {"doi": "10.1016/zip.1", "pmcid": "PMC999"}, "locator": "protocol.pdf", "label": "Protocol"},
                    request_url="https://www.ebi.ac.uk/europepmc/webservices/rest/PMC999/supplementaryFiles",
                    http_status=200, evidence=[zip_ev, xml_art],
                )],
                "references": [{"id": "r_zip", "channel": "epmc", "name": "protocol.pdf", "probe_ids": ["p_zip"]}],
                "files": [{"sha256": zip_art["sha256"], "bytes": zip_art["bytes"], "name": "supplements.zip",
                           "probe_ids": ["p_zip"],
                           "bindings": [{"ref_id": "r_zip", "member": "sub/protocol.pdf", "member_sha256": sha256_bytes(SAMPLE_PDF)}]}],
            })
            out = deliver_handoff_package(str(w), mode="ready_only")
            self.assertTrue(out["validation"]["ok"], out["validation"]["errors"])
            pkg = Path(out["package_dir"])
            self.assertEqual(json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))["scope"], "include+pending")

            # Add orphan file -> must fail!
            (pkg / "objects" / ("f" * 64)).write_bytes(b"orphan")
            bad = validate_handoff_package(pkg)
            self.assertFalse(bad["ok"])
            self.assertTrue(any("orphan" in e for e in bad["errors"]))


if __name__ == "__main__":
    unittest.main()
