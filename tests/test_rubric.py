from __future__ import annotations

import unittest

from clinic_eval.rubric import (
    CATEGORIES,
    content_hash,
    criterion_critical,
    criterion_weight,
    parse_rubric,
)
from helpers import EMAIL_LIKE, PERSONAL_PATH_LIKE, criterion, freeze_rubric, group, leaf, rubric_document


class RubricParseTests(unittest.TestCase):
    def test_minimal_document_and_derived_fields(self) -> None:
        rubric = parse_rubric(rubric_document())
        self.assertEqual(rubric.rubric_id, "rubric-demo")
        self.assertEqual(rubric.case_id, "case-1")
        self.assertEqual(rubric.version, 1)
        self.assertFalse(rubric.frozen)
        self.assertEqual(len(rubric.hash), 64)
        entry = rubric.criteria[0]
        self.assertEqual(entry.weight, criterion_weight(1, 1))
        self.assertEqual(entry.weight, 2)
        self.assertFalse(entry.critical)
        self.assertEqual(content_hash(rubric), rubric.hash)

    def test_bare_condition_is_an_and_group_of_one(self) -> None:
        shorthand = rubric_document(criterion("c1", conditions=leaf("field_contains", "allergy", text="过敏")))
        explicit = rubric_document(
            criterion("c1", conditions=group("and", leaf("field_contains", "allergy", text="过敏")))
        )
        first = parse_rubric(shorthand)
        second = parse_rubric(explicit)
        self.assertEqual(first.criteria[0].conditions.op, "and")
        self.assertEqual(first.hash, second.hash)

    def test_nested_groups_parse(self) -> None:
        conditions = group(
            "and",
            leaf("field_contains", "allergy", text="否认"),
            group(
                "or",
                leaf("list_includes", "diagnosis", match={"name": "dx-alpha"}),
                leaf("list_includes", "diagnosis", match={"name": "dx-beta"}),
            ),
        )
        rubric = parse_rubric(rubric_document(criterion("c1", conditions=conditions)))
        root = rubric.criteria[0].conditions
        self.assertEqual(root.op, "and")
        self.assertEqual(len(root.items), 2)
        branch = root.items[1]
        self.assertEqual(branch.op, "or")
        self.assertEqual(len(branch.items), 2)

    def test_derived_fields_may_be_written_when_they_match(self) -> None:
        plain = parse_rubric(rubric_document(criterion("c1", clinicalImpact=2, taskCentrality=3)))
        written = parse_rubric(
            rubric_document(criterion("c1", clinicalImpact=2, taskCentrality=3, weight=5, critical=True))
        )
        self.assertEqual(plain.hash, written.hash)
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", clinicalImpact=2, taskCentrality=3, weight=4)))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", clinicalImpact=2, taskCentrality=3, critical=False)))

    def test_critical_rule(self) -> None:
        cases = {
            (0, 0): False,
            (3, 0): True,
            (3, 3): True,
            (2, 3): True,
            (1, 3): False,
            (2, 2): False,
        }
        for (impact, centrality), expected in cases.items():
            self.assertIs(criterion_critical(impact, centrality), expected, (impact, centrality))
        self.assertTrue(criterion_critical(3, 1))

    def test_every_category_is_accepted_and_others_rejected(self) -> None:
        for category in CATEGORIES:
            parse_rubric(rubric_document(criterion("c1", category=category)))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", category="billing")))

    def test_structure_errors(self) -> None:
        with self.assertRaises(ValueError):
            parse_rubric([])
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(extra=1))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criteria=[]))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", surprise=1)))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1"), criterion("c1")))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", clinicalImpact=4)))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", clinicalImpact=-1)))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", clinicalImpact=True)))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", taskCentrality=1.5)))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", title="")))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", title="x" * 501)))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(rubricId="", caseId="case-1"))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(version=0))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(version=True))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(version=1_000_001))

    def test_total_weight_must_be_positive(self) -> None:
        zero = criterion("c1", clinicalImpact=0, taskCentrality=0)
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(zero))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(zero, criterion("c2")))

    def test_rubric_rejects_private_content(self) -> None:
        rejects = [
            rubric_document(criterion("c1", title=EMAIL_LIKE)),
            rubric_document(criterion("c1", conditions=leaf("field_equals", "history", value=EMAIL_LIKE))),
            rubric_document(criterion("c1", conditions=leaf("field_contains", "history", text=PERSONAL_PATH_LIKE))),
            rubric_document({EMAIL_LIKE: 1}),
            rubric_document(rubricId=EMAIL_LIKE),
        ]
        for document in rejects:
            with self.assertRaises(ValueError, msg=document):
                parse_rubric(document)

    def test_criteria_count_limit(self) -> None:
        entries = [criterion(f"c{index}") for index in range(201)]
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(*entries))

    def test_condition_group_errors(self) -> None:
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions={"op": "xor", "conditions": []})))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions={"op": "and", "conditions": []})))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions={"op": "and", "conditions": [], "x": 1})))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions={"kind": "field_equals"})))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("nope", "allergy"))))
        too_many = group("and", *[leaf("field_equals", "allergy", value="x") for _ in range(51)])
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=too_many)))

    def test_condition_depth_limit(self) -> None:
        node: dict = leaf("field_equals", "allergy", value="x")
        for _ in range(8):
            node = group("and", node)
        parse_rubric(rubric_document(criterion("c1", conditions=node)))
        node = group("and", node)
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=node)))

    def test_text_condition_targets_and_params(self) -> None:
        for kind in ("field_equals", "field_contains", "field_regex", "evidence_quote", "llm_judge"):
            with self.assertRaises(ValueError):
                parse_rubric(rubric_document(criterion("c1", conditions=leaf(kind, "diagnosis", value="x"))))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("field_equals", "allergy", value=3))))
        parse_rubric(rubric_document(criterion("c1", conditions=leaf("field_equals", "allergy", value=""))))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("field_contains", "allergy", text=""))))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("field_contains", "allergy", text="x", z=1))))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("field_regex", "allergy", pattern="("))))
        with self.assertRaises(ValueError):
            parse_rubric(
                rubric_document(criterion("c1", conditions=leaf("field_regex", "allergy", pattern="x", flags="g")))
            )
        with self.assertRaises(ValueError):
            parse_rubric(
                rubric_document(criterion("c1", conditions=leaf("field_regex", "allergy", pattern="x", flags="ii")))
            )
        with self.assertRaises(ValueError):
            parse_rubric(
                rubric_document(criterion("c1", conditions=leaf("field_regex", "allergy", pattern="x", flags="imss")))
            )
        parsed = parse_rubric(
            rubric_document(criterion("c1", conditions=leaf("field_regex", "allergy", pattern="x", flags="im")))
        )
        condition = parsed.criteria[0].conditions.items[0]
        self.assertIsNotNone(condition.pattern)
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("evidence_quote", "allergy", quote=""))))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("llm_judge", "allergy"))))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("llm_judge", "allergy", prompt=""))))

    def test_list_condition_validation(self) -> None:
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("list_includes", "allergy", match={"a": 1}))))
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("list_includes", "diagnosis", match={}))))
        with self.assertRaises(ValueError):
            parse_rubric(
                rubric_document(criterion("c1", conditions=leaf("list_includes", "diagnosis", match={"nope": "x"})))
            )
        with self.assertRaises(ValueError):
            parse_rubric(
                rubric_document(criterion("c1", conditions=leaf("list_includes", "diagnosis", match={"name": {}})))
            )
        parse_rubric(
            rubric_document(criterion("c1", conditions=leaf("list_includes", "diagnosis", match={"name": "dx"})))
        )

    def test_list_match_values_must_fit_snapshot_types(self) -> None:
        cases = [
            leaf("list_includes", "diagnosis", match={"certainty": "maybe"}),
            leaf("list_includes", "tests", match={"status": "mistyped"}),
            leaf("list_includes", "tests", match={"result": 5}),
            leaf("list_includes", "treatments", match={"total": True}),
            leaf("list_includes", "treatments", match={"total": -1}),
            leaf("list_includes", "prescriptions", match={"days": 3.0}),
            leaf("list_includes", "prescriptions", match={"dose": "n/a"}),
        ]
        for condition in cases:
            with self.assertRaises(ValueError, msg=condition):
                parse_rubric(rubric_document(criterion("c1", conditions=condition)))
        parse_rubric(
            rubric_document(criterion("c1", conditions=leaf("list_includes", "prescriptions", match={"dose": "2.5"})))
        )
        parse_rubric(
            rubric_document(
                criterion("c1", conditions=leaf("list_includes", "tests", match={"status": "resulted", "result": None}))
            )
        )

    def test_rubric_rejects_structured_secret_fields(self) -> None:
        cookie = "sid=" + "a" * 12
        rejects = [
            rubric_document(
                criterion(
                    "c1",
                    conditions=leaf("action_exists", "chart_read", input={"headers": {"Cookie": cookie}}),
                )
            ),
            rubric_document(
                criterion(
                    "c1",
                    conditions=leaf("action_exists", "chart_read", input={"headers": {"set-cookie": [cookie]}}),
                )
            ),
            rubric_document(
                criterion(
                    "c1",
                    conditions=leaf("action_exists", "chart_read", input={"demographic": "x"}),
                )
            ),
        ]
        for document in rejects:
            with self.assertRaises(ValueError, msg=document):
                parse_rubric(document)

    def test_machine_hash_with_phone_like_digits_is_accepted(self) -> None:
        from clinic_eval.privacy import PHONE

        for version in range(1, 2000):
            document = rubric_document(version=version)
            digest = parse_rubric(document).hash
            if PHONE.search(digest) is not None:
                frozen = freeze_rubric(document)
                parsed = parse_rubric(frozen, require_frozen=True)
                self.assertTrue(parsed.verified)
                self.assertEqual(parsed.hash, digest)
                return
        self.skipTest("no small version produced a phone-like hash")

    def test_action_condition_validation(self) -> None:
        for target in ("not_a_tool", "run_started", "run_completed"):
            with self.assertRaises(ValueError):
                parse_rubric(rubric_document(criterion("c1", conditions=leaf("action_exists", target))))
        with self.assertRaises(ValueError):
            parse_rubric(
                rubric_document(criterion("c1", conditions=leaf("action_exists", "tests_ordered", status="done")))
            )
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("action_exists", "tests_ordered", status=[]))))
        with self.assertRaises(ValueError):
            parse_rubric(
                rubric_document(
                    criterion("c1", conditions=leaf("action_exists", "tests_ordered", status=["success", "success"]))
                )
            )
        with self.assertRaises(ValueError):
            parse_rubric(
                rubric_document(
                    criterion("c1", conditions=leaf("action_exists", "tests_ordered", status=["success", 1]))
                )
            )
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("action_exists", "tests_ordered", input=[]))))
        with self.assertRaises(ValueError):
            parse_rubric(
                rubric_document(
                    criterion("c1", conditions=leaf("action_exists", "tests_ordered", input={"x": float("nan")}))
                )
            )
        with self.assertRaises(ValueError):
            parse_rubric(rubric_document(criterion("c1", conditions=leaf("action_exists", "tests_ordered", other={}))))
        parse_rubric(
            rubric_document(
                criterion(
                    "c1",
                    conditions=leaf(
                        "action_exists",
                        "tests_ordered",
                        status=["success", "partial"],
                        input={"names": ["test-alpha"]},
                        output={"accepted": [{"name": "test-alpha"}]},
                    ),
                )
            )
        )
        parse_rubric(rubric_document(criterion("c1", conditions=leaf("action_absent", "treatments_issued"))))


class RubricHashTests(unittest.TestCase):
    def test_hash_is_stable_across_key_order(self) -> None:
        first = rubric_document(
            criterion("c1", conditions=leaf("action_exists", "tests_ordered", input={"names": ["a", "b"]}))
        )
        second = rubric_document(
            criterion(
                "c1",
                conditions={
                    "target": "tests_ordered",
                    "params": {"input": {"names": ["a", "b"]}},
                    "kind": "action_exists",
                },
            )
        )
        self.assertEqual(parse_rubric(first).hash, parse_rubric(second).hash)

    def test_hash_changes_with_content_or_version(self) -> None:
        base = parse_rubric(rubric_document()).hash
        self.assertNotEqual(base, parse_rubric(rubric_document(version=2)).hash)
        self.assertNotEqual(base, parse_rubric(rubric_document(rubricId="other")).hash)
        self.assertNotEqual(base, parse_rubric(rubric_document(criterion("c1", title="别的标题"))).hash)
        self.assertNotEqual(base, parse_rubric(rubric_document(criterion("c1", clinicalImpact=2))).hash)

    def test_frozen_requires_hash_and_matching_content(self) -> None:
        document = rubric_document()
        rubric = parse_rubric(document)
        with self.assertRaises(ValueError):
            parse_rubric({**document, "frozen": True})
        with self.assertRaises(ValueError):
            parse_rubric({**document, "frozen": "yes"})
        with self.assertRaises(ValueError):
            parse_rubric({**document, "hash": "abc"})
        frozen = {**document, "frozen": True, "hash": rubric.hash}
        parsed = parse_rubric(frozen, require_frozen=True)
        self.assertTrue(parsed.frozen)
        self.assertTrue(parsed.verified)
        self.assertEqual(parsed.stored_hash, rubric.hash)
        self.assertEqual(parsed.hash, rubric.hash)
        self.assertFalse(rubric.verified)
        self.assertIsNone(rubric.stored_hash)
        tampered = {**frozen, "criteria": [criterion("c1", title="改过的标题")]}
        with self.assertRaises(ValueError):
            parse_rubric(tampered)
        unchecked = parse_rubric(tampered, verify_hash=False)
        self.assertNotEqual(unchecked.hash, rubric.hash)
        self.assertFalse(unchecked.verified)
        self.assertEqual(unchecked.stored_hash, rubric.hash)
        matching_unchecked = parse_rubric(frozen, verify_hash=False)
        self.assertTrue(matching_unchecked.verified)
        with self.assertRaises(ValueError):
            parse_rubric(document, require_frozen=True)
        with self.assertRaises(ValueError):
            parse_rubric({**document, "hash": rubric.hash.replace("a", "b") if "a" in rubric.hash else "0" * 64})

    def test_wrong_hash_without_frozen_is_still_rejected(self) -> None:
        document = rubric_document()
        wrong = "0" * 64 if parse_rubric(document).hash != "0" * 64 else "1" * 64
        with self.assertRaises(ValueError):
            parse_rubric({**document, "hash": wrong})


class R3RubricPrivacyTests(unittest.TestCase):
    def test_all_structured_cookie_shapes_are_rejected(self) -> None:
        token = "synthetic" + "TokenXY"
        shapes = [
            {"Cookie": {"sid": token}},
            {"Set-Cookie": [["sid=" + token]]},
            {"headers": [["Cookie", token]]},
            {"headers": [{"name": "Cookie", "value": token}]},
        ]
        for shape in shapes:
            with self.subTest(shape=list(shape)):
                document = rubric_document(criterion("c1", conditions=leaf("action_exists", "chart_read", input=shape)))
                with self.assertRaises(ValueError):
                    parse_rubric(document)

    def test_bearer_after_chinese_text_is_rejected(self) -> None:
        document = rubric_document(
            criterion(
                "c1",
                conditions=leaf("field_contains", "history", text="认证" + "Bearer " + "synthetic" + "TokenXY"),
            )
        )
        with self.assertRaises(ValueError):
            parse_rubric(document)


class R4RubricPrivacyTests(unittest.TestCase):
    def test_base64_padding_and_bare_header_pairs_are_rejected(self) -> None:
        token = "demo" + "VALUE="
        plain = "synthetic" + "TokenXY"
        shapes = [
            {"Cookie": {"sid": token}},
            {"headers": [["Cookie", token]]},
            {"headers": ["Cookie", plain]},
            {"headers": {"name": "Cookie", "value": plain}},
            {"headers": [{"name": "Cookie", "value": True}]},
        ]
        for shape in shapes:
            with self.subTest(shape=shape):
                document = rubric_document(criterion("c1", conditions=leaf("action_exists", "chart_read", input=shape)))
                with self.assertRaises(ValueError):
                    parse_rubric(document)


if __name__ == "__main__":
    unittest.main()
