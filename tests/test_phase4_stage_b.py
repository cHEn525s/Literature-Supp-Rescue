"""Pure-offline unit tests for Phase 4 (oncology extractors, Elsevier B1/CDN, Stage B2/B3 ego-browser)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from elsevier_supp_b1 import (
    fetch_elsevier_api_supplements,
    normalize_pii,
    parse_elsevier_full_xml,
    probe_elsevier_cdn,
    run_elsevier_b1,
)
from evidence_store import restore_public_url, sha256_bytes
from oncology_extractors import detect_explicit_no_supp, direct_supplement_urls, extract_oncology_candidates
from supp_common import write_json
from supp_stage_b import _sanitize_campus_html, export_ego_packet, ingest_ego_packet, run_campus_sb2

FAKE_PDF = b"%PDF-1.4\n" + (b"0123456789abcdef" * 800) + b"\n%%EOF\n"
FAKE_PDF_2 = b"%PDF-1.4\n" + (b"fedcba9876543210" * 800) + b"\n%%EOF\n"


class _FakeResp:
    def __init__(self, status: int, content: bytes = b"", url: str = "", ctype: str = "text/html", cdisp: str = "") -> None:
        self.status_code = status
        self.content = content
        self.text = content.decode("utf-8", errors="replace")
        self.url = url
        self.headers: dict[str, str] = {"content-type": ctype}
        if cdisp:
            self.headers["content-disposition"] = cdisp


class _FakeSession:
    def __init__(self, routes: dict[str, _FakeResp]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResp:
        self.calls.append(url)
        for key, resp in self.routes.items():
            if key in url:
                return resp
        return _FakeResp(404, b"Not Found", url=url)


class TestPhase4StageB(unittest.TestCase):
    def test_oncology_extractors_and_strict_no_supp(self) -> None:
        self.assertEqual(
            direct_supplement_urls("10.1200/JCO.20.02755", "ASCO"),
            ["https://ascopubs.org/doi/suppl/10.1200/jco.20.02755"],
        )
        asco_html = """<html><body>
          <a href="/doi/pdf/10.1200/JCO.20.02755">Full PDF</a>
          <a href="/doi/suppl/10.1200/JCO.20.02755/suppl_file/DS_JCO.20.02755.pdf">Data Supplement</a>
          <a href="/doi/suppl/10.1200/JCO.20.02755/suppl_file/Protocol_JCO.20.02755.pdf">Protocol</a>
          <a href="/doi/suppl/10.1200/JCO.20.02755/suppl_file/disclosures.pdf">Disclosures</a>
        </body></html>"""
        cands = extract_oncology_candidates(
            asco_html, "https://ascopubs.org/doi/suppl/10.1200/JCO.20.02755",
            doi="10.1200/jco.20.02755", publisher="ASCO", expand_repos=False,
        )
        names = sorted(c.filename for c in cands)
        self.assertEqual(names, ["DS_JCO.20.02755.pdf", "Protocol_JCO.20.02755.pdf"])

        nejm_html = """<html><body>
          <a href="/doi/suppl/10.1056/NEJMoa055531/suppl_file/nejmoa055531_appendix.pdf">Supplementary Appendix</a>
          <a href="/doi/suppl/10.1056/NEJMoa055531/suppl_file/nejmoa055531_protocol.pdf">Protocol</a>
          <a href="/doi/suppl/10.1056/NEJMoa055531/suppl_file/nejmoa055531_disclosures.pdf">Disclosure Forms</a>
        </body></html>"""
        nejm_names = sorted(c.filename for c in extract_oncology_candidates(
            nejm_html, "https://www.nejm.org/doi/full/10.1056/NEJMoa055531",
            doi="10.1056/nejmoa055531", publisher="NEJM", expand_repos=False,
        ))
        self.assertEqual(nejm_names, ["nejmoa055531_appendix.pdf", "nejmoa055531_protocol.pdf"])

        jama_html = """<html><body>
          <a href="https://cdn.jamanetwork.com/ama/content_public/journal/oncol/supp1.pdf">Supplement 1</a>
          <a href="https://cdn.jamanetwork.com/ama/content_public/journal/oncol/visual-abstract.pdf">Visual Abstract</a>
        </body></html>"""
        jama_cands = extract_oncology_candidates(
            jama_html, "https://jamanetwork.com/journals/jamaoncology/fullarticle/1",
            doi="10.1001/jamaoncol.2016.5580", publisher="JAMA", expand_repos=False,
        )
        self.assertEqual([c.filename for c in jama_cands], ["supp1.pdf"])

        # Strict handoff-v1 negative rules: explicit None / empty JSON-LD accepted; silent absence rejected
        self.assertEqual(
            detect_explicit_no_supp("<section id='supplementary-material'><h2>Supplementary</h2><p>None.</p></section>")[0],
            "explicit_none",
        )
        jsonld = "<script type='application/ld+json'>{\"@type\":\"MedicalScholarlyArticle\",\"identifier\":\"10.1093/annonc/x\",\"supplementaryMaterial\":[]}</script>"
        self.assertEqual(detect_explicit_no_supp(jsonld, "10.1093/annonc/x")[0], "complete_attachment_inventory")
        self.assertEqual(detect_explicit_no_supp("<html><body><article><p>Main text only.</p></article></body></html>")[0], "")


    def test_webvpn_restore_and_elsevier_api_and_cdn(self) -> None:
        restored = restore_public_url(
            "https://webvpn.example.edu/https/77726476706e69737468656265737421/doi/suppl/10.1200/jco.20.02755?token=sec&a=1",
            webvpn_base="https://webvpn.example.edu",
            fallback_public_url="https://ascopubs.org/doi/full/10.1200/jco.20.02755",
        )
        self.assertEqual(restored, "https://ascopubs.org/doi/suppl/10.1200/jco.20.02755?a=1")
        scrubbed = _sanitize_campus_html(
            "<html><body>Access via webvpn.example.edu for Demo University</body></html>",
            webvpn_base="https://webvpn.example.edu", inst_markers=["Demo University"],
        ).decode("utf-8")
        self.assertNotIn("webvpn.example.edu", scrubbed)
        self.assertNotIn("Demo University", scrubbed)

        self.assertEqual(normalize_pii("S0140-6736(10)61121-X"), "S014067361061121X")
        xml = """<full-text-retrieval-response xmlns:prism="http://prismstandard.org/namespaces/basic/2.0/"><coredata>
            <prism:doi>10.1016/s0140-6736(10)61121-x</prism:doi>
            <pii>S0140-6736(10)61121-X</pii>
            <link rel="scidir" href="https://www.sciencedirect.com/science/article/pii/S014067361061121X"/>
          </coredata><objects>
            <object ref="main">1-s2.0-S014067361061121X-main.pdf</object>
            <object ref="mmc1">1-s2.0-S014067361061121X-mmc1.pdf</object>
          </objects><originalText><body/></originalText></full-text-retrieval-response>"""
        parsed = parse_elsevier_full_xml(xml)
        self.assertEqual(parsed["pii"], "S014067361061121X")
        self.assertTrue(parsed["has_fulltext"])
        self.assertEqual([o["filename"] for o in parsed["mmc_objects"]], ["mmc1.pdf"])

        with tempfile.TemporaryDirectory() as td:
            w = Path(td)
            obj_d, ev_d = w / "_staging" / "objects", w / "_staging" / "evidence"
            entry = {"source_id": "s1", "doi": "10.1016/s0140-6736(10)61121-x", "title": "Lancet RCT", "pdf_sha256": "0" * 64}
            # 1. Elsevier API 200 + object download
            sess_ok = _FakeSession({
                "view=FULL": _FakeResp(200, xml.encode(), url="https://api.elsevier.com/content/article/doi/10.1016%2Fs0140-6736(10)61121-x?view=FULL", ctype="application/xml"),
                "/object/eid/": _FakeResp(200, FAKE_PDF, url="https://api.elsevier.com/content/object/eid/1-s2.0-S014067361061121X-mmc1.pdf", ctype="application/pdf"),
            })
            res = fetch_elsevier_api_supplements(sess_ok, entry, "SECRET_KEY_123", "", obj_d, ev_d)
            self.assertEqual(res["status"], "rescued")
            self.assertEqual(len(res["files"]), 1)
            for p in ev_d.iterdir():
                self.assertNotIn("SECRET_KEY_123", p.read_text(encoding="utf-8", errors="ignore"))

            # 2. Elsevier CDN 200 -> exact 2-artifact ordered evidence; 404 -> unknown (never miss)
            sess_cdn = _FakeSession({
                "1-s2.0-S014067361061121X-mmc1.pdf": _FakeResp(
                    200, FAKE_PDF, url="https://ars.els-cdn.com/content/image/1-s2.0-S014067361061121X-mmc1.pdf",
                    ctype="application/pdf", cdisp="attachment; filename=mmc1.pdf",
                ),
            })
            cdn_ok = probe_elsevier_cdn(sess_cdn, {**entry, "elsevier_pii": "S014067361061121X"}, obj_d, ev_d)
            self.assertEqual(cdn_ok["status"], "rescued")
            ev_pair = cdn_ok["probes"][0]["evidence"]
            self.assertEqual(len(ev_pair), 2)
            ev0 = json.loads((ev_d / ev_pair[0]["sha256"]).read_text(encoding="utf-8"))
            ev1 = json.loads((ev_d / ev_pair[1]["sha256"]).read_text(encoding="utf-8"))
            self.assertEqual(ev0["pii"], "S014067361061121X")
            self.assertEqual(ev0["file_sha256"], sha256_bytes(FAKE_PDF))
            self.assertEqual(ev1, {"doi": "10.1016/s0140-6736(10)61121-x", "pii": "S014067361061121X"})

            cdn_404 = probe_elsevier_cdn(_FakeSession({}), {**entry, "elsevier_pii": "S014067361061121X"}, obj_d, ev_d)
            self.assertEqual(cdn_404["status"], "failed")
            self.assertEqual(cdn_404["probes"][0]["outcome"], "unknown")

            # 3. Preflight 3-fail circuit breaker trips and does not prematurely route untouched items
            entries = [{"source_id": f"e{i}", "doi": f"10.1016/s0140-6736(10)6112{i}-x", "publisher": "Elsevier",
                        "current_bucket": "SB1_ELSEVIER_API", "priority": "high"} for i in range(4)]
            write_json(w / "_state" / "supp_master.json", {"entries": entries})
            sess_403 = _FakeSession({"view=FULL": _FakeResp(403, b"NOT_ENTITLED", url="https://api.elsevier.com/content/article/doi/x")})
            b1_out = run_elsevier_b1(w, sess_403, api_key="K", delay_min=0.0, delay_max=0.0, preflight_fail_limit=3)
            self.assertTrue(b1_out["preflight_tripped"])
            self.assertEqual(b1_out["processed"], 3)
            self.assertEqual(b1_out["routed"], {})


    def test_sb2_interleave_stoploss_and_ego_export_ingest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w = Path(td)
            body_sha = sha256_bytes(FAKE_PDF_2)
            entries = [
                {"source_id": "a1", "doi": "10.1200/jco.1", "publisher": "ASCO", "title": "A1", "current_bucket": "SB2_CAMPUS_DIRECT", "priority": "high"},
                {"source_id": "a2", "doi": "10.1200/jco.2", "publisher": "ASCO", "title": "A2", "current_bucket": "SB2_CAMPUS_DIRECT", "priority": "high"},
                {"source_id": "a3", "doi": "10.1200/jco.3", "publisher": "ASCO", "title": "A3", "current_bucket": "SB2_CAMPUS_DIRECT", "priority": "high"},
                {"source_id": "n1", "doi": "10.1056/nejmoa1", "publisher": "NEJM", "title": "N1", "current_bucket": "SB2_CAMPUS_DIRECT", "priority": "high", "pdf_sha256": body_sha},
                {"source_id": "j1", "doi": "10.1001/jamaoncol.1", "publisher": "JAMA", "title": "J1", "current_bucket": "SB2_CAMPUS_DIRECT", "priority": "verify"},
                {"source_id": "o1", "doi": "10.1093/annonc/1", "publisher": "OUP", "title": "O1", "current_bucket": "SB2_CAMPUS_DIRECT", "priority": "verify"},
            ]
            write_json(w / "_state" / "supp_master.json", {"entries": entries})

            nejm_page = (
                "<html><head><meta name='citation_doi' content='10.1056/nejmoa1'></head><body>"
                "<a href='/doi/suppl/10.1056/nejmoa1/suppl_file/appendix.pdf'>Appendix</a></body></html>"
            ).encode()
            jama_none = (
                "<html><head><meta name='citation_doi' content='10.1001/jamaoncol.1'></head><body>"
                "<section id='supplementary-material'><h2>Supplementary</h2><p>None.</p></section></body></html>"
            ).encode()
            oup_silent = (
                "<html><head><meta name='citation_doi' content='10.1093/annonc/1'></head><body>"
                "<div>Access provided by Test Campus</div><article><p>Main text only.</p></article></body></html>"
            ).encode()

            sess = _FakeSession({
                "10.1200/jco": _FakeResp(403, b"Just a moment... cf-challenge", url="https://ascopubs.org/doi/suppl/10.1200/jco"),
                "appendix.pdf": _FakeResp(200, FAKE_PDF, url="https://www.nejm.org/doi/suppl/10.1056/nejmoa1/suppl_file/appendix.pdf", ctype="application/pdf"),
                "10.1056/nejmoa1": _FakeResp(200, nejm_page, url="https://www.nejm.org/doi/full/10.1056/nejmoa1"),
                "10.1001/jamaoncol.1": _FakeResp(200, jama_none, url="https://jamanetwork.com/journals/jamaoncology/fullarticle/1"),
                "10.1093/annonc/1": _FakeResp(200, oup_silent, url="https://academic.oup.com/annonc/article/1"),
            })
            sleeps: list[float] = []
            clock = [100.0]

            def _fake_sleep(sec: float) -> None:
                sleeps.append(sec)
                clock[0] += sec

            out = run_campus_sb2(
                w, sess, mode="campus", min_host_interval=35.0, delay_min=0.0, delay_max=0.0,
                expand_repos=False, sleep_fn=_fake_sleep, clock_fn=lambda: clock[0],
            )
            self.assertEqual(out["stopped_publishers"], ["ASCO"])
            self.assertEqual(out["counts"]["rescued:ok"], 1)
            self.assertEqual(out["counts"]["confirmed_no_supp:confirmed_no_supp"], 1)
            self.assertEqual(out["counts"]["failed:fetch_failed"], 1)  # OUP silent -> unknown, NOT miss!
            self.assertTrue(any(s >= 35.0 for s in sleeps))

            # Export SB3 ego-browser packet (a1, a2, o1 routed to SB3)
            exp = export_ego_packet(w)
            self.assertEqual(exp["count"], 3)
            pkt = Path(exp["packet_dir"])
            self.assertTrue((pkt / "EGO_SUPP_BRIEF.md").is_file())

            # Simulate ego-browser downloads: a1 has valid PDF + body-duplicate (duplicate rejected!), o1 has unverified no_supp -> deferred
            (pkt / "downloads" / "a1").mkdir(parents=True, exist_ok=True)
            (pkt / "downloads" / "a1" / "DS_a1.pdf").write_bytes(FAKE_PDF)
            (pkt / "downloads" / "a1" / "dup_body.pdf").write_bytes(FAKE_PDF_2)
            # Mark a1 with body_sha so dup_body.pdf is rejected
            m = json.loads((w / "_state" / "supp_master.json").read_text(encoding="utf-8"))
            for e in m["entries"]:
                if e["source_id"] == "a1":
                    e["pdf_sha256"] = body_sha
            write_json(w / "_state" / "supp_master.json", m)

            (pkt / "results.jsonl").write_text(
                json.dumps({"source_id": "a1", "status": "rescued",
                            "page_url": "https://webvpn.example.edu/https/77726476706e69737468656265737421/doi/suppl/10.1200/jco.1"}) + "\n"
                + json.dumps({"source_id": "o1", "status": "no_supp", "note": "no html attached"}) + "\n",
                encoding="utf-8",
            )
            ing = ingest_ego_packet(w, pkt, webvpn_base="https://webvpn.example.edu")
            self.assertEqual(ing["ingested"]["rescued"], 1)
            self.assertEqual(ing["ingested"]["rejected_file"], 1)
            self.assertEqual(ing["ingested"]["deferred"], 1)


if __name__ == "__main__":
    unittest.main()
