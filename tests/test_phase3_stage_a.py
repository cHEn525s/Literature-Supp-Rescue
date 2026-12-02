"""Offline unit tests for Phase 3 (evidence_store, body_clues v1 facts, open_publisher helpers)."""
from __future__ import annotations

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

from body_clues import CLUE_RULES_VERSION, compute_text_digest, scan_body_pdf
from evidence_store import inspect_zip_members, make_probe, public_https_url, sanitize_html_evidence, store_artifact
from open_publisher_fetcher import _count_unresolved_controls, _is_false_positive_candidate, _verify_html_identity
from supp_finder import Candidate


class TestPhase3StageA(unittest.TestCase):
    def test_public_https_and_html_sanitize(self) -> None:
        u = public_https_url("http://example.org/a?id=1&token=secret&ticket=xyz")
        self.assertEqual(u, "https://example.org/a?id=1")
        html = (
            "<html><head><title>Paper</title><meta name='citation_doi' content='10.1007/x'/>"
            "<style>body{color:red}</style><script>alert(1)</script>"
            "<script type='application/ld+json'>{\"@type\":\"Article\"}</script></head>"
            "<body><section>Supplementary</section></body></html>"
        )
        out = sanitize_html_evidence(html).decode("utf-8")
        self.assertIn("citation_doi", out)
        self.assertIn("application/ld+json", out)
        self.assertNotIn("alert(1)", out)
        self.assertNotIn("color:red", out)

    def test_zip_member_inspection_and_probe(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("sub/mmc1.pdf", b"%PDF-1.4 sample")
        members = inspect_zip_members(buf.getvalue())
        self.assertEqual(len(members), 1)
        self.assertEqual(members[0]["basename"], "mmc1.pdf")
        self.assertEqual(len(members[0]["member_sha256"]), 64)

        with tempfile.TemporaryDirectory() as td:
            art = store_artifact(Path(td), b"{\"ok\":true}", "application/json")
            pr = make_probe(
                probe_id="p1", channel="epmc", method="epmc_package", outcome="found",
                facts={"matched": {"doi": "10.1007/x"}, "locator": "zip", "label": "ZIP"},
                request_url="https://example.org/pkg.zip", http_status=200, evidence=[art],
            )
            self.assertEqual(pr["route"]["http_status"], 200)
            self.assertEqual(pr["evidence"][0]["sha256"], art["sha256"])

    def test_body_miss_facts_and_html_identity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            sha = "a" * 64
            (cache / f"{sha}.json").write_text(
                json.dumps({"pages": [{"pdf_page": 1, "text": "Standard oncology RCT results text." * 4}], "blocked": False}),
                encoding="utf-8",
            )
            res = scan_body_pdf(Path(td) / "no.pdf", sha, cache)
            f = res["probe_facts"]
            self.assertEqual(f["clue_rules_version"], CLUE_RULES_VERSION)
            self.assertEqual(f["match_count"], 0)
            self.assertEqual(f["text_digest"], compute_text_digest([(1, "Standard oncology RCT results text." * 4)]))

        html = "<html><head><meta name='citation_doi' content='10.1007/s123'></head><body><button>Download Supplementary</button></body></html>"
        basis, matched = _verify_html_identity(html, {"doi": "10.1007/s123", "title": "T"})
        self.assertEqual(basis, "doi")
        self.assertEqual(matched["doi"], "10.1007/s123")
        self.assertEqual(_count_unresolved_controls(html), 1)
        self.assertTrue(_is_false_positive_candidate(
            Candidate(url="https://link.springer.com/content/pdf/10.1007/s00280-018-3588-6.pdf", filename="s00280-018-3588-6.pdf"),
            "10.1007/s00280-018-3588-6",
        ))
        self.assertTrue(_is_false_positive_candidate(
            Candidate(url="https://link.springer.com/subjects/nutritional-supplements", filename="nutritional-supplements"),
            "10.1007/s00280-018-3588-6",
        ))
        self.assertFalse(_is_false_positive_candidate(
            Candidate(url="https://static-content.springer.com/esm/art%3A10.1007%2Fs00280/MediaObjects/280_MOESM1_ESM.pdf", filename="280_MOESM1_ESM.pdf"),
            "10.1007/s00280-018-3588-6",
        ))


if __name__ == "__main__":
    unittest.main()
