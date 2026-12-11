"""Offline unit tests for Stage 0 generic input loading, clue/XML scanning, 4-tier likelihood & A1-B3 bucketing."""
from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import openpyxl
from body_clues import CLUE_RULES_VERSION, scan_text_pages, scan_xml_text
from input_reader import load_generic_inputs
from supp_ledger import assign_initial_bucket, classify_supp_likelihood, next_queue
from supp_triage import run_triage


class TestPhase2GenericTriage(unittest.TestCase):
    def test_clue_rules_version_and_xml_scan(self) -> None:
        self.assertEqual(CLUE_RULES_VERSION, "body-clue-v2")
        xml_hit = b"<article><body><p>" + (b"x " * 120) + b"See Data Supplement and Table S1 online.</p></body></article>"
        res_hit = scan_xml_text(xml_hit)
        self.assertEqual(res_hit["body_channel"]["state"], "found")
        self.assertEqual(res_hit["body_channel"]["source"], "pmc_xml")
        xml_miss = b"<article><body><p>" + (b"clinical trial outcome text " * 15) + b"</p></body></article>"
        res_miss = scan_xml_text(xml_miss)
        self.assertEqual(res_miss["body_channel"]["state"], "miss")
        pages_hit = scan_text_pages([(1, "Protocol available at https://figshare.com/articles/12345 for review.")])
        self.assertIn("https://figshare.com/articles/12345", pages_hit["body_urls"])

    def test_likelihood_guardrail_non_pmc_has_suppl_n(self) -> None:
        entry = {"doi": "10.1056/nejmoa999999", "publisher": "NEJM", "body": {"state": "unknown"},
                 "epmc": {"state": "miss", "has_suppl_flag": "N"}, "body_urls": [], "relation_urls": []}
        lh, _ = classify_supp_likelihood(entry)
        self.assertEqual(lh, "UNKNOWN")
        ed = {**entry, "pub_type": "Editorial"}
        self.assertEqual(classify_supp_likelihood(ed)[0], "UNLIKELY")
        miss_body = {**entry, "body": {"state": "miss", "source": "pdf"}}
        self.assertEqual(classify_supp_likelihood(miss_body)[0], "UNLIKELY")
        rel_hit = {**entry, "relation_urls": ["https://doi.org/10.6084/m9.figshare.1"]}
        self.assertEqual(classify_supp_likelihood(rel_hit)[0], "CONFIRMED")
        self.assertEqual(assign_initial_bucket(rel_hit)[0], "A2")

    def test_generic_inputs_and_lr_body_xlsx_not_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bib = root / "g1.bib"
            bib.write_text("@article{k1,\n  title={Trial One},\n  doi={10.1016/j.clon.2025.01.001},\n  year={2025}\n}\n", encoding="utf-8")
            lr_xlsx = root / "下载情况.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["序号", "题名", "DOI", "状态"])
            ws.append([1, "Trial One", "10.1016/j.clon.2025.01.001", "已取得"])
            ws.append([2, "Editorial Note", "10.1200/jco.2025.01.002", "已取得"])
            wb.save(lr_xlsx)
            csv_p = root / "g2.csv"
            with csv_p.open("w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["title", "doi", "type"])
                w.writerow(["Trial One Dup", "10.1016/j.clon.2025.01.001", "article"])
                w.writerow(["No DOI Paper", "", "article"])
            manifest, recs = load_generic_inputs([str(bib), str(lr_xlsx), str(csv_p)])
            self.assertEqual(len(manifest), 3)
            self.assertTrue(all(not r["prior_completed"] for r in recs))
            by_doi = [r for r in recs if r["doi"] == "10.1016/j.clon.2025.01.001"]
            self.assertEqual(len({r["canonical_uid"] for r in by_doi}), 1)

    def test_triage_offline_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            csv_p = root / "batch.csv"
            with csv_p.open("w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["title", "doi", "pmcid", "type"])
                w.writerow(["PMC Study", "10.1001/jama.2025.1", "PMC123456", "article"])
                w.writerow(["Elsevier Study", "10.1016/j.lancet.2025.1", "", "article"])
                w.writerow(["Letter to the editor: reply", "10.1200/jco.2025.9", "", "letter"])
                w.writerow(["Missing ID Paper", "", "", "article"])
            work = root / "work"
            with patch("supp_triage.recover_doi_by_title", return_value=("", "")):
                summ = run_triage([str(csv_p)], str(work), offline=True)
            self.assertEqual(summ["canonical_unique"], 4)
            sd = work / "_state"
            self.assertEqual(len(next_queue(sd, "A1")), 1)
            self.assertEqual(len(next_queue(sd, "B1")), 1)
            self.assertEqual(len(next_queue(sd, "B2", triage_filter="default")), 0)
            self.assertEqual(len(next_queue(sd, "B2", triage_filter="all")), 1)


if __name__ == "__main__":
    unittest.main()
