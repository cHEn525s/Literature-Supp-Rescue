"""Offline unit tests for Stage B: B1 built-in CDN fallback, breather, no hard caps, B2 stop-loss & B3 ego."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import requests
from elsevier_supp_b1 import run_elsevier_b1
from evidence_store import store_artifact
from supp_common import write_json
from supp_ledger import load_master
from supp_stage_b import export_ego_packet, ingest_ego_packet, run_campus_b2


class TestPhase4StageB(unittest.TestCase):
    def test_b1_builtin_cdn_fallback_and_breather_no_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wdir = Path(td) / "work"
            sd = wdir / "_state"
            obj_dir = wdir / "_staging" / "objects"
            art = store_artifact(obj_dir, b"%PDF-1.4\n" + b"0" * 2048, "application/pdf")
            entries = [
                {"uid": f"e{i}", "canonical_uid": f"e{i}", "doi": f"10.1016/j.x.2025.{i}",
                 "publisher": "Elsevier", "current_bucket": "B1", "supp_likelihood": "CONFIRMED",
                 "terminal": False, "terminal_reason": ""}
                for i in range(1, 4)
            ]
            write_json(sd / "supp_master.json", {"schema_version": 2, "entries": entries})
            sleeps: list[float] = []

            def fake_api(_s, entry, *_a):
                if entry["uid"] == "e1":
                    return {"status": "rescued", "reason": "ok", "xml_http_200": True, "probes": [], "references": [],
                            "files": [{"sha256": art["sha256"], "bytes": art["bytes"], "name": "mmc1.pdf"}]}
                return {"status": "failed", "reason": "not_entitled", "pii": "S0000000000000001", "probes": [], "references": [], "files": []}

            def fake_cdn(_s, entry, *_a, **_kw):
                if entry["uid"] == "e2":
                    return {"status": "rescued", "reason": "ok", "probes": [], "references": [],
                            "files": [{"sha256": art["sha256"], "bytes": art["bytes"], "name": "mmc2.pdf"}]}
                return {"status": "failed", "reason": "cdn_miss", "probes": [], "references": [], "files": []}

            with patch("elsevier_supp_b1.fetch_elsevier_api_supplements", side_effect=fake_api), \
                 patch("elsevier_supp_b1.probe_elsevier_cdn", side_effect=fake_cdn):
                res = run_elsevier_b1(
                    wdir, requests.Session(), api_key="k", delay_min=0.1, delay_max=0.1,
                    breather_every=2, breather_sec=99, cdn_delay=0.0, sleep_fn=sleeps.append,
                )
            self.assertEqual(res["processed"], 3)
            self.assertIn(99, sleeps)
            by_u = {e["uid"]: e for e in load_master(sd)["entries"]}
            self.assertEqual(by_u["e3"]["current_bucket"], "B3")

    def test_b2_stop_loss_and_b3_export_ingest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wdir = Path(td) / "work"
            sd = wdir / "_state"
            entries = [
                {"uid": f"a{i}", "canonical_uid": f"a{i}", "doi": f"10.1200/jco.2025.{i}",
                 "title": f"Trial {i}", "publisher": "ASCO", "current_bucket": "B2",
                 "supp_likelihood": "LIKELY", "terminal": False, "terminal_reason": ""}
                for i in range(1, 4)
            ]
            write_json(sd / "supp_master.json", {"schema_version": 2, "entries": entries})
            with patch("supp_stage_b.fetch_campus_oncology_paper",
                       return_value={"status": "failed", "reason": "blocked_cf", "probes": [], "references": [], "files": []}):
                r2 = run_campus_b2(wdir, requests.Session(), delay_min=0.0, delay_max=0.0, min_host_interval=0.0, sleep_fn=lambda _: None)
            self.assertEqual(r2["stopped_publishers"], ["ASCO"])
            self.assertEqual(r2["processed"], 2)
            exp = export_ego_packet(wdir)
            self.assertEqual(exp["count"], 2)
            pkt = Path(exp["packet_dir"])
            dl = pkt / "downloads" / "a1"
            dl.mkdir(parents=True, exist_ok=True)
            (dl / "protocol.pdf").write_bytes(b"%PDF-1.4\n" + b"A" * 2048)
            (pkt / "results.jsonl").write_text(json.dumps({"uid": "a1", "status": "rescued", "page_url": "https://ascopubs.org/doi/10.1200/jco.2025.1"}) + "\n", encoding="utf-8")
            ing = ingest_ego_packet(wdir, pkt)
            self.assertEqual(ing["ingested"]["rescued"], 1)


if __name__ == "__main__":
    unittest.main()
