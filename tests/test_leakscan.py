from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import EMAIL_LIKE, PERSONAL_PATH_LIKE

from clinic_eval.leakscan import main, parse_denylist, scan_history, scan_text, scan_tree

REPO_ROOT = Path(__file__).resolve().parents[1]
DENYLIST = "# a comment\n\nsecret-word\nre:ticket-\\d{3}\n"


def git(repo: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=" + "test@" + "example.com", *arguments],
        check=True,
        capture_output=True,
    )


class RuleTests(unittest.TestCase):
    def test_denylist_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deny.txt"
            path.write_text(DENYLIST, encoding="utf-8")
            rules = parse_denylist(path)
        self.assertEqual([name for name, _ in rules], ["deny.txt:3", "deny.txt:4"])

    def test_literals_ignore_case_and_regexes_are_honoured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deny.txt"
            path.write_text(DENYLIST, encoding="utf-8")
            rules = parse_denylist(path)
        hits = scan_text("has Secret-WORD here\nnothing to see\nticket-123 done\n", rules)
        self.assertEqual([(hit["rule"], hit["line"]) for hit in hits], [("deny.txt:3", 1), ("deny.txt:4", 3)])


class BuiltinRuleTests(unittest.TestCase):
    def test_contact_details_tokens_and_paths(self) -> None:
        text = f"mail {EMAIL_LIKE}\n" + "sk-" + "b" * 20 + "\n" + PERSONAL_PATH_LIKE + "\n"
        hits = scan_text(text, [])
        self.assertEqual(
            [(hit["rule"], hit["line"]) for hit in hits], [("email", 1), ("token", 2), ("personal_path", 3)]
        )

    def test_placeholder_addresses_are_allowed(self) -> None:
        self.assertEqual(scan_text("write to " + "someone@" + "example.com" + " for help\n", []), [])

    def test_clean_text_has_no_hits(self) -> None:
        self.assertEqual(scan_text("plain text\nwith 12345 numbers\n", []), [])


class TreeTests(unittest.TestCase):
    def test_tree_scan_skips_binary_files_and_generated_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # The denylist lives outside the scanned tree: it names what it hunts.
            denylist = Path(tmp) / "deny.txt"
            denylist.write_text(DENYLIST, encoding="utf-8")
            root = Path(tmp) / "tree"
            (root / "runs").mkdir(parents=True)
            (root / "b.png").write_bytes(b"\x89PNG secret-word\0")
            (root / "a.txt").write_text("keep secret-word here\n", encoding="utf-8")
            (root / "runs" / "out.txt").write_text("secret-word\n", encoding="utf-8")
            rules = parse_denylist(denylist)
            hits = scan_tree(root, rules)
        self.assertEqual([(hit["path"], hit["rule"], hit["line"]) for hit in hits], [("a.txt", "deny.txt:3", 1)])

    def test_hit_excerpt_is_trimmed(self) -> None:
        hit = scan_text("x" * 500 + " " + EMAIL_LIKE, [])[0]
        self.assertLessEqual(len(str(hit["excerpt"])), 120)


class HistoryTests(unittest.TestCase):
    def test_removed_content_is_still_found_in_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git(root, "init", "-q")
            (root / "notes.txt").write_text("first version secret-word\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "add notes")
            (root / "notes.txt").write_text("cleaned version\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "clean notes")
            (root / "deny.txt").write_text("secret-word\n", encoding="utf-8")
            rules = parse_denylist(root / "deny.txt")
            (root / "deny.txt").unlink()
            tree_hits = scan_tree(root, rules)
            history_hits = scan_history(root, rules)
        self.assertEqual(tree_hits, [])
        self.assertTrue(history_hits)
        self.assertEqual(len({hit["commit"] for hit in history_hits}), 2)
        self.assertTrue(all(hit["rule"] == "deny.txt:1" for hit in history_hits))

    def test_repository_self_scan_is_clean(self) -> None:
        self.assertEqual(scan_tree(REPO_ROOT), [])
        self.assertEqual(scan_history(REPO_ROOT), [])


class MainTests(unittest.TestCase):
    def test_exit_code_reflects_hits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            denylist = Path(tmp) / "deny.txt"
            denylist.write_text("secret-word\n", encoding="utf-8")
            root = Path(tmp) / "tree"
            root.mkdir()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(root), "--denylist", str(denylist)]), 0)
                (root / "notes.txt").write_text("a secret-word\n", encoding="utf-8")
                self.assertEqual(main([str(root), "--denylist", str(denylist)]), 1)


if __name__ == "__main__":
    unittest.main()
