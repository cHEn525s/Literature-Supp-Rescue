"""Offline unit tests for Phase 2 (body_clues, supp_common, supp_ledger)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from body_clues import scan_body_pdf
from supp_common import append_jsonl, classify_publisher, norm_doi
from supp_ledger import assign_initial_bucket, interleave_by_publisher, next_queue, route_failures, save_master


class TestPhase2Triage(unittest.TestCase):
    def test_norm_doi_and_publisher(self) -> None:
        self.assertEqual(norm_doi("https://doi.org/10.1007/s40259-023-00639-wpt-article"), "10.1007/s40259-023-00639-w")
        self.assertEqual(norm_doi("10.1002/(SICI)1097-0142(1999)85:1<1::AID-CNCR1>3.0.CO;2-Y"),
                         "10.1002/(sici)1097-0142(1999)85:1<1::aid-cncr1>3.0.co;2-y")
        self.assertEqual(classify_publisher("10.1200/JCO.2023.1"), "ASCO")
        self.assertEqual(classify_publisher("10.1056/NEJMoa2000001"), "NEJM")
        self.assertEqual(classify_publisher("10.1093/annonc/mdx001"), "OUP")

    def test_oncology_body_clues_via_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            samples = [
                ("s1", "Full analysis is available in the Data Supplement (online only).", "enhanced"),
                ("s2", "Baseline metrics appear in eTable 2 and Supplement 1.", "enhanced"),
                ("s3", "See appendix pp 3-8 and https://links.lww.com/SLA/E123 for full tables.", "enhanced"),
                ("s4", "Supplementary Table 1 lists adverse events.", "strict"),
                ("s5", "Patients received standard chemotherapy with median follow-up of 24 months." * 3, "none"),
                ("s6", "Appendix\nThe following investigators participated in this study: Dr A. Smith." * 2, "none"),
                ("s7", "See Online for appendix and detailed baseline characteristics." * 2, "enhanced"),
            ]
            for sha, text, expected_tier in samples:
                (cache / f"{sha}.json").write_text(
                    json.dumps({"pages": [{"pdf_page": 1, "text": text}], "blocked": False}),
                    encoding="utf-8",
                )
                res = scan_body_pdf(Path(td) / "missing.pdf", sha, cache)
                self.assertEqual(res["match_tier"], expected_tier, sha)
                if sha == "s3":
                    self.assertIn("https://links.lww.com/SLA/E123", res["body_urls"])

    def test_bucketing_and_dag_routing(self) -> None:
        b1, p1 = assign_initial_bucket({"doi": "10.1016/j.ejca.2023.1", "publisher": "Elsevier", "body": {"state": "found"}})
        self.assertEqual((b1, p1), ("SB1_ELSEVIER_API", "high"))
        b2, p2 = assign_initial_bucket({"doi": "10.1200/jco.1", "publisher": "ASCO", "epmc": {"package_url": "https://ebi/zip"}})
        self.assertEqual((b2, p2), ("SA1_EPMC_ZIP", "high"))
        b3, p3 = assign_initial_bucket({"doi": "10.1097/sla.1", "publisher": "LWW", "body_urls": ["https://links.lww.com/X/1"]})
        self.assertEqual((b3, p3), ("SA2_OPEN_DIRECT", "high"))

        with tempfile.TemporaryDirectory() as td:
            st = Path(td)
            save_master(st, {"entries": [
                {"source_id": "a", "publisher": "ASCO", "current_bucket": "SB2_CAMPUS_DIRECT", "priority": "high", "terminal_reason": ""},
                {"source_id": "b", "publisher": "OUP", "current_bucket": "SB2_CAMPUS_DIRECT", "priority": "verify", "terminal_reason": ""},
                {"source_id": "c", "publisher": "ASCO", "current_bucket": "SB2_CAMPUS_DIRECT", "priority": "high", "terminal_reason": ""},
            ]})
            q = next_queue(st, "SB2_CAMPUS_DIRECT")
            self.assertEqual([x["publisher"] for x in q], ["ASCO", "OUP", "ASCO"])
            append_jsonl(st / "supp_attempts.jsonl", {"source_id": "a", "bucket": "SB2_CAMPUS_DIRECT", "status": "failed", "reason": "blocked_cf"})
            append_jsonl(st / "supp_attempts.jsonl", {"source_id": "b", "bucket": "SB2_CAMPUS_DIRECT", "status": "confirmed_no_supp", "reason": "confirmed_no_supp"})
            append_jsonl(st / "supp_attempts.jsonl", {"source_id": "c", "bucket": "SB2_CAMPUS_DIRECT", "status": "deferred", "reason": "quota_cap"})
            res = route_failures(st, "SB2_CAMPUS_DIRECT")
            self.assertEqual(res["moved"], {"SB3_EGO_BROWSER": 1})
            self.assertEqual(res["terminated"], {"confirmed_no_supp": 1})
            self.assertEqual([x["source_id"] for x in next_queue(st, "SB2_CAMPUS_DIRECT")], ["c"])


if __name__ == "__main__":
    unittest.main()
