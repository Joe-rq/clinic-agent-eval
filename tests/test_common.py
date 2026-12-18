from __future__ import annotations

import io
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from clinic_eval import common
from clinic_eval.common import (
    MAX_DEPTH,
    emit_json,
    ensure_distinct_output,
    in_time_order,
    is_naive_ts,
    is_nonnegative_number,
    is_number,
    load_jsonl,
    try_parse_ts,
    write_jsonl,
    write_text,
)

UTC = timezone.utc
LONE_SURROGATE = chr(0xD800)


class TimestampTests(unittest.TestCase):
    def test_accepted_forms(self) -> None:
        self.assertEqual(try_parse_ts("2026-01-01T00:00:00Z"), datetime(2026, 1, 1, tzinfo=UTC))
        self.assertEqual(try_parse_ts("2026-01-01T00:00:00.000Z"), datetime(2026, 1, 1, tzinfo=UTC))
        self.assertEqual(try_parse_ts("2026-01-01T00:00:00.5Z"), datetime(2026, 1, 1, microsecond=500000, tzinfo=UTC))
        self.assertEqual(try_parse_ts("2026-01-01T00:00:00.123456Z").microsecond, 123456)
        self.assertEqual(try_parse_ts("2026-01-02T09:00:00+08:00"), datetime(2026, 1, 2, 1, tzinfo=UTC))
        self.assertEqual(try_parse_ts("2026-01-01T23:00:00-00:30").utcoffset(), timedelta(minutes=-30))

    def test_rejected_forms(self) -> None:
        for bad in (
            "2026-01-01T00:00:00",
            "2026-01-01T00:00Z",
            "20260101T000000Z",
            "2026-01-01 00:00:00Z",
            "2026-01-01T24:00:00Z",
            "2026-01-01T00:00:00+08",
            "2026-01-01T00:00:00+25:00",
            "2026-01-01T00:00:00+08:60",
            "2026-01-01T00:00:00.1234567Z",  # finer than a microsecond
            "２０２６-０１-０１T００:００:００Z",  # full-width digits
            "2026-02-30T00:00:00Z",
            "2026-01-01T00:00:00ZZ",
            " 2026-01-01T00:00:00Z",
            "",
            None,
            12345,
        ):
            with self.subTest(value=bad):
                self.assertIsNone(try_parse_ts(bad))

    def test_naive_detection(self) -> None:
        self.assertTrue(is_naive_ts("2026-01-01T00:00:00"))
        self.assertTrue(is_naive_ts("2026-01-01T00:00:00.5"))
        self.assertFalse(is_naive_ts("2026-01-01T00:00:00Z"))
        self.assertFalse(is_naive_ts("yesterday"))

    def test_in_time_order(self) -> None:
        records = [
            {"ts": "2026-01-01T00:00:02Z", "id": 2},
            {"ts": "garbage", "id": 9},
            {"ts": "2026-01-01T00:00:00.500Z", "id": "b"},
            {"ts": "2026-01-01T00:00:00Z", "id": "a"},
            {"ts": "2026-01-01T08:00:00+08:00", "id": "same"},
        ]
        self.assertEqual([item["id"] for item in in_time_order(records)], ["a", "same", "b", 2, 9])


class NumberTests(unittest.TestCase):
    def test_is_nonnegative_number(self) -> None:
        for good in (0, 0.0, 10, 1.5):
            self.assertTrue(is_nonnegative_number(good), good)
        for bad in (-1, True, "10", None, float("nan"), float("inf"), float("-inf")):
            self.assertFalse(is_nonnegative_number(bad), bad)

    def test_arbitrarily_large_integers_are_numbers(self) -> None:
        self.assertTrue(is_nonnegative_number(10**400))
        self.assertFalse(is_number(True))


class JsonlTests(unittest.TestCase):
    def write(self, text: str) -> Path:
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8", newline="")
        handle.write(text)
        handle.close()
        self.addCleanup(lambda: Path(handle.name).unlink(missing_ok=True))
        return Path(handle.name)

    def test_malformed_line_is_reported_with_its_number(self) -> None:
        with self.assertRaisesRegex(ValueError, r"line 2: invalid JSON"):
            load_jsonl(self.write('{"a": 1}\n{"a": \n'))
        with self.assertRaisesRegex(ValueError, "line 1: event must be an object"):
            load_jsonl(self.write("[1, 2]\n"))

    def test_non_standard_constants_are_rejected(self) -> None:
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant), self.assertRaisesRegex(ValueError, "line 1: invalid JSON"):
                load_jsonl(self.write('{"durationMs": ' + constant + "}\n"))

    def test_nesting_is_bounded(self) -> None:
        within = '{"a":' * MAX_DEPTH + "1" + "}" * MAX_DEPTH
        self.assertEqual(len(load_jsonl(self.write(within + "\n"))), 1)
        too_deep = '{"a":' * (MAX_DEPTH + 1) + "1" + "}" * (MAX_DEPTH + 1)
        with self.assertRaisesRegex(ValueError, f"line 1: nesting deeper than {MAX_DEPTH}"):
            load_jsonl(self.write(too_deep + "\n"))
        with self.assertRaisesRegex(ValueError, "line 1:"):
            load_jsonl(self.write('{"a":' * 100000 + "\n"))

    def test_overflowing_numbers_and_duplicate_keys_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "line 1: invalid JSON"):
            load_jsonl(self.write('{"durationMs": 1e999}\n'))
        with self.assertRaisesRegex(ValueError, r"line 1: invalid JSON: duplicate key\Z") as raised:
            load_jsonl(self.write('{"a": 1, "a": 2}\n'))
        self.assertNotIn("'a'", str(raised.exception))
        with self.assertRaisesRegex(ValueError, "duplicate key"):
            load_jsonl(self.write('{"a": {"b": 1, "b": 2}}\n'))
        huge = "9" * 400
        self.assertEqual(load_jsonl(self.write('{"n": ' + huge + "}\n"))[0]["n"], int(huge))

    def test_float_literals_must_round_trip(self) -> None:
        self.assertEqual(load_jsonl(self.write('{"x": 0.1, "y": 1e-5}\n'))[0], {"x": 0.1, "y": 1e-5})
        for bad in ("9007199254740993.0", "1e-999", "0.10000000000000000555", "1e-99999999999999999999"):
            with self.subTest(literal=bad), self.assertRaisesRegex(ValueError, "cannot be represented exactly"):
                load_jsonl(self.write('{"x": ' + bad + "}\n"))

    def test_invalid_utf8_is_reported_with_its_line(self) -> None:
        path = Path(tempfile.mkdtemp()) / "bad.jsonl"
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        path.write_bytes(b"{}\n{}\n\xff\n")
        with self.assertRaisesRegex(ValueError, "line 3: invalid UTF-8"):
            load_jsonl(path)

    def test_byte_order_mark_and_blank_lines(self) -> None:
        path = self.write("\ufeff" + '{"a": 1}\n\n  \n{"b": 2}\n')
        self.assertEqual([sorted(event) for event in load_jsonl(path)], [["a"], ["b"]])


class WriteTests(unittest.TestCase):
    def test_failure_leaves_the_existing_file_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.json"
            target.write_text("previous", encoding="utf-8")
            with mock.patch.object(common.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    write_text(target, "new content")
            self.assertEqual(target.read_text(encoding="utf-8"), "previous")
            self.assertEqual([path.name for path in Path(tmp).iterdir()], ["out.json"])

    def test_lone_surrogate_is_written_as_an_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.jsonl"
            write_jsonl(target, [{"caseId": "case-" + LONE_SURROGATE}])
            text = target.read_text(encoding="utf-8")
            reloaded = load_jsonl(target)
        self.assertIn("\\ud800", text)
        self.assertEqual(reloaded, [{"caseId": "case-" + LONE_SURROGATE}])

    def test_permissions_follow_a_normal_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fresh, existing = Path(tmp) / "fresh.txt", Path(tmp) / "existing.txt"
            existing.write_text("old", encoding="utf-8")
            existing.chmod(0o640)
            previous = os.umask(0o022)
            try:
                write_text(fresh, "a")
                write_text(existing, "b")
                fresh_mode = stat.S_IMODE(fresh.stat().st_mode)
            finally:
                os.umask(previous)
            self.assertEqual(fresh_mode, 0o644)
            self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o640)

    def test_a_symlink_is_written_through(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            original, alias = Path(tmp) / "original.txt", Path(tmp) / "alias.txt"
            original.write_text("old", encoding="utf-8")
            os.symlink(original, alias)
            write_text(alias, "new")
            self.assertTrue(alias.is_symlink())
            self.assertEqual(original.read_text(encoding="utf-8"), "new")

    def test_a_dangling_symlink_is_written_through_too(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target, alias = Path(tmp) / "target.txt", Path(tmp) / "alias.txt"
            os.symlink(target, alias)
            write_text(alias, "new")
            self.assertTrue(alias.is_symlink())
            self.assertEqual(target.read_text(encoding="utf-8"), "new")

    def test_a_file_with_more_than_one_hard_link_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            original, twin = Path(tmp) / "original.txt", Path(tmp) / "twin.txt"
            original.write_text("old", encoding="utf-8")
            os.link(original, twin)
            with self.assertRaisesRegex(ValueError, "hard link"):
                write_text(original, "new")
            self.assertEqual(twin.read_text(encoding="utf-8"), "old")

    @unittest.skipIf(not hasattr(os, "mkfifo"), "no FIFOs on this platform")
    def test_a_special_file_is_not_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Path(tmp) / "out.fifo"
            os.mkfifo(pipe)
            with self.assertRaisesRegex(ValueError, "not a regular file"):
                write_text(pipe, "x")
            self.assertTrue(stat.S_ISFIFO(pipe.lstat().st_mode))

    def test_a_new_file_honours_the_umask(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            previous = os.umask(0o077)
            try:
                mode = stat.S_IMODE(write_text(Path(tmp) / "fresh.txt", "a").stat().st_mode)
            finally:
                os.umask(previous)
        self.assertEqual(mode, 0o600)

    def test_output_must_differ_from_the_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            with self.assertRaisesRegex(ValueError, "--output must differ"):
                ensure_distinct_output(trace, trace)
            with self.assertRaisesRegex(ValueError, "--output must differ"):
                ensure_distinct_output(Path(tmp) / ".." / Path(tmp).name / "trace.jsonl", trace)
            ensure_distinct_output(Path(tmp) / "summary.json", trace)

    def test_output_is_compared_by_file_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            trace.write_text("{}\n", encoding="utf-8")
            link = Path(tmp) / "alias.jsonl"
            os.symlink(trace, link)
            with self.assertRaisesRegex(ValueError, "--output must differ"):
                ensure_distinct_output(link, trace)
            ensure_distinct_output(Path(tmp) / "other.jsonl", trace)

    def test_emit_json_survives_odd_characters(self) -> None:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            emit_json({"error": "bad " + LONE_SURROGATE + " character"})
        self.assertIn("bad \\ud800 character", buffer.getvalue())


class OutputIdentityTests(unittest.TestCase):
    def test_a_dot_dot_through_a_missing_directory_is_the_same_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "readme.md"
            trace.write_text("x", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "--output must differ"):
                ensure_distinct_output(Path(tmp) / "missing-dir" / ".." / "readme.md", trace)

    def test_a_case_variant_is_the_same_file_on_a_case_insensitive_system(self) -> None:
        import sys

        if sys.platform != "darwin":
            self.skipTest("needs a case-insensitive file system")
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "readme.md"
            trace.write_text("x", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "--output must differ"):
                ensure_distinct_output(Path(tmp) / "missing-dir" / ".." / "README.md", trace)


if __name__ == "__main__":
    unittest.main()
