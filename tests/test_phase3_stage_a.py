"""Offline unit tests for Stage A A1->A2->B1/B2/B3 routing and handoff generation."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from supp_common import write_json
from supp_ledger import load_master, route_failures
from supp_stage_a import run_stage_a


class TestPhase3StageA(unittest.TestCase):
    def test_stage_a_routes_with_aligned_buckets_and_skips_unlikely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wdir = Path(td) / "work"
            sd = wdir / "_state"
            write_json(sd / "supp_master.json", {
                "schema_version": 2,
                "entries": [
                    {"uid": "g_0001", "canonical_uid": "g_0001", "doi": "10.1007/s001", "pmcid": "PMC1",
                     "publisher": "Springer", "current_bucket": "A1", "supp_likelihood": "CONFIRMED",
                     "terminal": False, "terminal_reason": "", "body_urls": [], "relation_urls": []},
                    {"uid": "g_0002", "canonical_uid": "g_0001", "doi": "10.1007/s001", "pmcid": "PMC1",
                     "publisher": "Springer", "current_bucket": "A1", "supp_likelihood": "CONFIRMED",
                     "terminal": False, "terminal_reason": "", "body_urls": [], "relation_urls": []},
                    {"uid": "g_0003", "canonical_uid": "g_0003", "doi": "10.1007/s002", "pmcid": "",
                     "publisher": "Springer", "current_bucket": "A2", "supp_likelihood": "UNLIKELY",
                     "terminal": False, "terminal_reason": "", "body_urls": [], "relation_urls": []},
                ],
            })
            with patch("supp_stage_a.fetch_pmc_supplements", return_value={"status": "failed", "reason": "epmc_no_supp", "probes": [], "references": [], "files": []}), \
                 patch("supp_stage_a.fetch_open_publisher", return_value={"status": "failed", "reason": "blocked_cf", "probes": [], "references": [], "files": []}) as mock_open:
                out = run_stage_a(str(wdir), triage_filter="default", delay=0.0)
            self.assertEqual(mock_open.call_count, 1)
            entries = {e["uid"]: e for e in load_master(sd)["entries"]}
            self.assertEqual(entries["g_0001"]["current_bucket"], "B3")
            self.assertEqual(entries["g_0002"]["current_bucket"], "B3")
            self.assertEqual(entries["g_0003"]["current_bucket"], "A2")
            handoff_txt = Path(out["handoff_b"]).read_text(encoding="utf-8")
            self.assertIn("已弃用 WebVPN", handoff_txt)
            self.assertNotIn("SA1_EPMC_ZIP", handoff_txt)

    def test_route_failures_preserves_deferred(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td) / "_state"
            write_json(sd / "supp_master.json", {
                "schema_version": 2,
                "entries": [{"uid": "u1", "canonical_uid": "u1", "publisher": "ASCO", "current_bucket": "B2",
                             "supp_likelihood": "LIKELY", "terminal": False, "terminal_reason": ""}],
            })
            (sd / "supp_attempts.jsonl").write_text('{"uid":"u1","bucket":"B2","status":"deferred","reason":"timeout"}\n', encoding="utf-8")
            moved = route_failures(sd, "B2")
            self.assertEqual(moved["moved"], {})
            self.assertEqual(load_master(sd)["entries"][0]["current_bucket"], "B2")


if __name__ == "__main__":
    unittest.main()
