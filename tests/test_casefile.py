from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from clinic_eval.casefile import doses_per_day, load_case, parse_case
from helpers import case_document


class CaseSpecTests(unittest.TestCase):
    def test_a_valid_document_builds_a_case(self) -> None:
        case = parse_case(case_document())
        self.assertEqual(case.case_id, "case-demo")
        self.assertEqual(case.initial_chart["chiefComplaint"], "咳嗽两天")
        self.assertEqual(case.fallback_reply, "我不太清楚。")
        self.assertEqual(case.time_budget_seconds, 600.0)
        self.assertIsNotNone(case.patient_script[0].pattern.search("咳嗽多久了"))

    def test_catalog_search_matches_names_and_synonyms_without_case(self) -> None:
        case = parse_case(case_document())
        self.assertEqual([item["name"] for item in case.catalog_search("tests", "血常规")], ["test-alpha"])
        self.assertEqual([item["name"] for item in case.catalog_search("tests", "CBC")], ["test-alpha"])
        self.assertEqual(case.catalog_search("tests", "不存在的检查"), [])
        self.assertEqual([item["name"] for item in case.catalog_search("medications", "")], ["med-alpha"])
        self.assertEqual(case.catalog_search("medications", "")[0]["doseUnit"], "片")

    def test_presentation_fills_a_missing_chief_complaint(self) -> None:
        case = parse_case(case_document(initialChart={}))
        self.assertEqual(case.initial_chart, {"chiefComplaint": "咳嗽两天"})
        explicit = parse_case(case_document(initialChart={"chiefComplaint": "自定义主诉"}))
        self.assertEqual(explicit.initial_chart["chiefComplaint"], "自定义主诉")

    def test_a_minimal_case_needs_only_its_id(self) -> None:
        case = parse_case({"caseId": "case-min"})
        self.assertEqual((case.title, case.presentation, case.initial_chart), ("", "", {}))
        self.assertEqual(case.patient_script, ())

    def test_doses_per_day_reads_a_chinese_frequency(self) -> None:
        self.assertEqual(doses_per_day("每日2次"), 2)
        self.assertEqual(doses_per_day("每日 3 次，饭后"), 3)
        self.assertEqual(doses_per_day("每日一次"), 1)
        self.assertIsNone(doses_per_day("每日0次"))
        self.assertIsNone(doses_per_day("每日9999次"))
        self.assertIsNone(doses_per_day("每日" + "9" * 500 + "次"))

    def test_optionals_are_kept(self) -> None:
        case = parse_case(case_document(timeBudgetSeconds=90, rubricRef="rubric-1", referenceRun="ref.jsonl"))
        self.assertEqual(case.time_budget_seconds, 90.0)
        self.assertEqual(case.rubric_ref, "rubric-1")
        self.assertEqual(case.reference_run, "ref.jsonl")

    def test_bad_documents_are_rejected(self) -> None:
        cases = {
            "missing caseId": case_document(caseId=""),
            "unknown top key": case_document(extra=1),
            "unknown chart field": case_document(initialChart={"mystery": "x"}),
            "chart value not text": case_document(initialChart={"history": 3}),
            "bad regex": case_document(patientScript=[{"match": "(", "reply": "x"}]),
            "result for unknown test": case_document(results={"test-alpha": {"text": "x"}, "test-beta": {"text": "y"}}),
            "missing test result": case_document(results={}),
            "negative delay": case_document(results={"test-alpha": {"text": "x", "delayMs": -1}}),
            "duplicate catalog name": case_document(
                catalog={
                    "tests": [{"name": "test-alpha"}, {"name": "test-alpha"}],
                    "diagnoses": [],
                    "medications": [],
                    "treatments": [],
                },
                results={"test-alpha": {"text": "x"}},
            ),
            "unknown catalog kind": case_document(catalog={"tests": [], "mystery": []}),
            "zero budget": case_document(timeBudgetSeconds=0),
            "zero pack size": case_document(
                catalog={
                    "tests": [],
                    "diagnoses": [],
                    "medications": [{"name": "med-alpha", "packSize": 0}],
                    "treatments": [],
                },
                results={},
            ),
            "unknown medication field": case_document(
                catalog={
                    "tests": [],
                    "diagnoses": [],
                    "medications": [{"name": "med-alpha", "packsize": 10}],
                    "treatments": [],
                },
                results={},
            ),
            "script missing reply": case_document(patientScript=[{"match": "咳"}]),
            "unknown script field": case_document(patientScript=[{"match": "咳", "reply": "x", "repl": "y"}]),
            "result missing text": case_document(results={"test-alpha": {"delayMs": 0}}),
            "unknown result field": case_document(results={"test-alpha": {"text": "x", "delayMS": 1}}),
        }
        for label, document in cases.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                parse_case(document)

    def test_load_case_reads_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "case.json"
            path.write_text(json.dumps(case_document(), ensure_ascii=False), encoding="utf-8")
            self.assertEqual(load_case(path).case_id, "case-demo")
            path.write_text("{", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_case(path)

    def test_an_unknown_private_key_is_not_echoed(self) -> None:
        key = "Bearer\t" + "DEMO_ONLY_XYZ"
        with self.assertRaises(ValueError) as caught:
            parse_case({"caseId": "c", key: 1})
        self.assertNotIn("DEMO_ONLY_XYZ", str(caught.exception))
        self.assertIn("token", str(caught.exception))

    def test_private_content_in_a_case_is_rejected(self) -> None:
        from helpers import EMAIL_LIKE

        with self.assertRaisesRegex(ValueError, "email"):
            parse_case(case_document(presentation=EMAIL_LIKE))
        with self.assertRaisesRegex(ValueError, "email"):
            parse_case(case_document(results={"test-alpha": {"text": "联系 " + EMAIL_LIKE}}))


if __name__ == "__main__":
    unittest.main()
