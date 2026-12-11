"""Offline unit tests for Stage C LR-style 4-deliverable output, canonical reuse & 4-equation verification."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from input_reader import load_generic_inputs
from supp_common import write_json
from supp_deliver import deliver_supplements, verify_delivery


class TestPhase5Deliver(unittest.TestCase):
    def test_four_deliverables_bib_lossless_and_canonical_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bib1 = root / "grpA.bib"
            bib1.write_text(
                "@article{k1,\n  title={Paper One},\n  doi={10.1016/j.x.2025.01},\n  year={2025}\n}\n\n"
                "@article{k2,\n  title={Paper Two},\n  doi={10.1200/jco.2025.02},\n  year={2025}\n}\n\n"
                "@article{k3,\n  title={Editorial},\n  doi={10.1200/jco.2025.03},\n  type={Editorial},\n  year={2025}\n}\n",
                encoding="utf-8",
            )
            bib2 = root / "grpB.bib"
            bib2.write_text(
                "@article{kb1,\n  title={Paper One Dup},\n  doi={10.1016/j.x.2025.01},\n  year={2025}\n}\n",
                encoding="utf-8",
            )
            wdir = root / "work"
            sd, obj_dir = wdir / "_state", wdir / "_staging" / "objects"
            obj_dir.mkdir(parents=True, exist_ok=True)
            pdf_bytes = b"%PDF-1.4\n" + b"S" * 1024
            xml_bytes = b"<xml>metadata shell</xml>"
            pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
            xml_sha = hashlib.sha256(xml_bytes).hexdigest()
            (obj_dir / pdf_sha).write_bytes(pdf_bytes)
            (obj_dir / xml_sha).write_bytes(xml_bytes)

            entries = [
                {"uid": "grpA_0001", "canonical_uid": "grpA_0001", "group": "grpA", "source_path": str(bib1),
                 "source_format": "bib", "row_index": 1, "number": "1", "cite_key": "k1", "title": "Paper One",
                 "doi": "10.1016/j.x.2025.01", "publisher": "Elsevier", "supp_likelihood": "CONFIRMED",
                 "current_bucket": "B1", "terminal": False, "terminal_reason": "", "body": {"state": "found", "source": "pdf"}, "body_clues": ["Table S1"]},
                {"uid": "grpA_0002", "canonical_uid": "grpA_0002", "group": "grpA", "source_path": str(bib1),
                 "source_format": "bib", "row_index": 2, "number": "2", "cite_key": "k2", "title": "Paper Two",
                 "doi": "10.1200/jco.2025.02", "publisher": "ASCO", "supp_likelihood": "CONFIRMED",
                 "current_bucket": "B2", "terminal": True, "terminal_reason": "confirmed_no_supp", "body": {"state": "unknown"}},
                {"uid": "grpA_0003", "canonical_uid": "grpA_0003", "group": "grpA", "source_path": str(bib1),
                 "source_format": "bib", "row_index": 3, "number": "3", "cite_key": "k3", "title": "Editorial",
                 "doi": "10.1200/jco.2025.03", "publisher": "ASCO", "supp_likelihood": "UNLIKELY", "likelihood_basis": "non_research_type",
                 "current_bucket": "B2", "terminal": False, "terminal_reason": "", "body": {"state": "unknown"}},
                {"uid": "grpB_0001", "canonical_uid": "grpA_0001", "group": "grpB", "source_path": str(bib2),
                 "source_format": "bib", "row_index": 1, "number": "1", "cite_key": "kb1", "title": "Paper One Dup",
                 "doi": "10.1016/j.x.2025.01", "publisher": "Elsevier", "supp_likelihood": "CONFIRMED",
                 "current_bucket": "B1", "terminal": False, "terminal_reason": "", "body": {"state": "found", "source": "pdf"}, "body_clues": ["Table S1"]},
            ]
            manifest = [
                {"group": "grpA", "uid_prefix": "grpA", "source_path": str(bib1), "source_format": "bib", "companion_xlsx": "", "input_count": 3},
                {"group": "grpB", "uid_prefix": "grpB", "source_path": str(bib2), "source_format": "bib", "companion_xlsx": "", "input_count": 1},
            ]
            write_json(sd / "supp_master.json", {"schema_version": 2, "entries": entries})
            write_json(sd / "manifest.json", manifest)
            (sd / "supp_rescued.jsonl").write_text(json.dumps({
                "at": "2026-12-11T00:00:00Z", "uid": "grpA_0001", "bucket": "B1", "source": "elsevier_api",
                "files": [{"sha256": pdf_sha, "name": "appendix.pdf"}, {"sha256": xml_sha, "name": "shell.xml"}],
            }) + "\n", encoding="utf-8")
            (sd / "supp_attempts.jsonl").write_text(json.dumps({
                "at": "2026-12-11T00:00:00Z", "uid": "grpA_0001", "bucket": "B1", "source": "elsevier_api", "status": "rescued", "reason": "ok", "files_count": 1,
            }) + "\n", encoding="utf-8")

            out_dir = root / "deliver"
            res = deliver_supplements(wdir, out_dir)
            self.assertTrue(res["all_pass"], res)
            self.assertTrue((out_dir / "grpA" / "补充材料" / "001-10.1016_j.x.2025.01" / "appendix.pdf").is_file())
            self.assertFalse((out_dir / "grpA" / "补充材料" / "001-10.1016_j.x.2025.01" / "shell.xml").exists())
            self.assertTrue((out_dir / "grpB" / "补充材料" / "001-10.1016_j.x.2025.01" / "appendix.pdf").is_file())
            self.assertEqual(res["groups"][0]["unlikely_skipped"], 1)
            self.assertTrue((out_dir / "grpA" / "grpA-2-1.bib").is_file())
            self.assertIn("@article{k3,", (out_dir / "grpA" / "grpA-2-1.bib").read_text(encoding="utf-8"))

            recheck = verify_delivery(out_dir, wdir)
            self.assertTrue(recheck["all_pass"])

            # Verify delivered Excel is recognized as a supplement table for incremental re-runs
            _, reloaded = load_generic_inputs([str(out_dir / "grpA" / "补充材料下载情况.xlsx")])
            by_k = {r["cite_key"]: r["prior_completed"] for r in reloaded}
            self.assertEqual(by_k["k1"], "已取得")
            self.assertEqual(by_k["k2"], "确认无附件")
            self.assertEqual(by_k["k3"], "")


if __name__ == "__main__":
    unittest.main()
