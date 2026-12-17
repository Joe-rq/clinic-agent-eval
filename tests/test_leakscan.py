from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path

from clinic_eval.leakscan import main, parse_denylist, scan_history, scan_text, scan_tree
from helpers import EMAIL_LIKE, PERSONAL_PATH_LIKE, PHONE_LIKE, run_cli

REPO_ROOT = Path(__file__).resolve().parents[1]
DENYLIST = "# a comment\n\nsecret-word\nre:ticket-\\d{3}\n"


def git(repo: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=" + "test@" + "example.com", *arguments],
        check=True,
        capture_output=True,
    )


def write_denylist(directory: Path, text: str = DENYLIST) -> list:
    path = directory / "deny.txt"
    path.write_text(text, encoding="utf-8")
    return parse_denylist(path)


def hits_found(text: str, rules: list) -> list[tuple[str, int]]:
    return [(hit["rule"], hit["line"]) for hit in scan_text(text, rules)]


class RuleTests(unittest.TestCase):
    def test_denylist_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = write_denylist(Path(tmp))
        self.assertEqual([rule.name for rule in rules], ["deny.txt:3", "deny.txt:4"])

    def test_literals_ignore_case_and_regexes_are_honoured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = write_denylist(Path(tmp))
        hits = scan_text("has Secret-WORD here\nnothing to see\nticket-123 done\n", rules, path="notes.txt")
        self.assertEqual([(hit["rule"], hit["line"]) for hit in hits], [("deny.txt:3", 1), ("deny.txt:4", 3)])
        self.assertEqual({hit["path"] for hit in hits}, {"notes.txt"})


class BuiltinRuleTests(unittest.TestCase):
    def test_contact_details_credentials_and_home_paths(self) -> None:
        text = f"mail {EMAIL_LIKE}\nphone {PHONE_LIKE}\n" + "sk-" + "b" * 20 + "\n" + PERSONAL_PATH_LIKE + "\n"
        text += "-----BEGIN " + "PRIVATE KEY-----" + "\n"
        self.assertEqual(
            hits_found(text, []), [("email", 1), ("phone", 2), ("token", 3), ("personal_path", 4), ("private_key", 5)]
        )

    def test_placeholder_addresses_are_allowed(self) -> None:
        self.assertEqual(scan_text("write to " + "someone@" + "example.com" + " for help\n", []), [])

    def test_clean_text_has_no_hits(self) -> None:
        self.assertEqual(scan_text("plain text\nwith 12345 numbers\nand /etc/hosts\n", []), [])

    def test_hit_excerpt_is_trimmed(self) -> None:
        hit = scan_text("x" * 500 + " " + EMAIL_LIKE, [])[0]
        self.assertLessEqual(len(str(hit["excerpt"])), 120)


class TreeTests(unittest.TestCase):
    def make_tree(self, root: Path) -> None:
        root.mkdir(parents=True)
        (root / "runs").mkdir()
        (root / "sub" / "deep").mkdir(parents=True)
        (root / "b.png").write_bytes(b"\x89PNG secret-word\0")
        for relative in ("a.txt", "runs/out.txt", "sub/deep/c.txt"):
            (root / relative).write_text("keep secret-word here\n", encoding="utf-8")

    def test_tree_scan_is_ordered_and_skips_binary_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # The denylist lives outside the scanned tree: it names what it hunts.
            rules = write_denylist(Path(tmp))
            root = Path(tmp) / "tree"
            self.make_tree(root)
            hits = scan_tree(root, rules)
            excluded = scan_tree(root, rules, exclude=["runs"])
        self.assertEqual(
            [(hit["path"], hit["rule"], hit["line"]) for hit in hits],
            [("a.txt", "deny.txt:3", 1), ("runs/out.txt", "deny.txt:3", 1), ("sub/deep/c.txt", "deny.txt:3", 1)],
        )
        self.assertEqual([hit["path"] for hit in excluded], ["a.txt", "sub/deep/c.txt"])

    def test_generated_directories_are_never_walked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            self.make_tree(root)
            (root / ".venv" / "lib").mkdir(parents=True)
            (root / ".venv" / "lib" / "x.txt").write_text("secret-word\n", encoding="utf-8")
            hits = scan_tree(root, write_denylist(Path(tmp)))
        self.assertEqual([hit["path"] for hit in hits], ["a.txt", "runs/out.txt", "sub/deep/c.txt"])


class HistoryTests(unittest.TestCase):
    def test_removed_content_is_still_found_in_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            git(root, "init", "-q")
            (root / "notes.txt").write_text("first version secret-word\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "add notes")
            (root / "notes.txt").write_text("cleaned version\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "clean notes")
            rules = write_denylist(Path(tmp))
            tree_hits = scan_tree(root, rules)
            history_hits = scan_history(root, rules)
        self.assertEqual(tree_hits, [])
        self.assertEqual(len({hit["commit"] for hit in history_hits}), 2)
        self.assertEqual(len(history_hits), 2)
        self.assertTrue(all(hit["rule"] == "deny.txt:3" for hit in history_hits))

    def test_repository_self_scan_is_clean(self) -> None:
        self.assertEqual(scan_tree(REPO_ROOT), [])


class MainTests(unittest.TestCase):
    def test_exit_code_reflects_hits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            denylist = Path(tmp) / "deny.txt"
            denylist.write_text("secret-word\n", encoding="utf-8")
            root = Path(tmp) / "tree"
            root.mkdir()
            self.assertEqual(main([str(root), "--denylist", str(denylist)]), 0)
            (root / "notes.txt").write_text("a secret-word\n", encoding="utf-8")
            (root / "runs").mkdir()
            (root / "runs" / "notes.txt").write_text("a secret-word\n", encoding="utf-8")
            self.assertEqual(main([str(root), "--denylist", str(denylist), "--exclude", "runs"]), 1)

    def test_cli_reports_every_hit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            denylist = Path(tmp) / "deny.txt"
            denylist.write_text("secret-word\n", encoding="utf-8")
            root = Path(tmp) / "tree"
            root.mkdir()
            (root / "a.txt").write_text("secret-word\n", encoding="utf-8")
            (root / "b.txt").write_text("secret-word\n", encoding="utf-8")
            code, output = run_cli("leak-scan", str(root), "--denylist", str(denylist))
        self.assertEqual(code, 1)
        self.assertEqual(output.count('"rule": "deny.txt:1"'), 2)


if __name__ == "__main__":
    unittest.main()
