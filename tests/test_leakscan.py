from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clinic_eval.leakscan import Rule, parse_denylist, scan_history, scan_text, scan_tree
from helpers import EMAIL_LIKE, PERSONAL_PATH_LIKE, PHONE_LIKE, PRIVATE_KEY_LIKE, run_cli

REPO_ROOT = Path(__file__).resolve().parents[1]
DENYLIST = "# a comment\n\nsecret-word\nre:ticket-\\d{3}\n"
SECRET = "secret-word"


def git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=" + "test@" + "example.com", *arguments],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def rules_in(directory: Path, text: str = DENYLIST) -> list:
    """Write a denylist into ``directory`` and return its rules."""
    path = directory / "deny.txt"
    path.write_text(text, encoding="utf-8")
    return parse_denylist(path)


def rules_of(hits: list[dict]) -> list[tuple[str, int]]:
    return [(hit["rule"], hit["line"]) for hit in hits]


class RuleTests(unittest.TestCase):
    def test_denylist_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            with_bom = Path(tmp) / "bom.txt"
            with_bom.write_text("\ufeff" + "other-word\n", encoding="utf-8")
            bad = Path(tmp) / "bad.txt"
            bad.write_text("re:ticket-(\\d{3}\n", encoding="utf-8")
            self.assertEqual([rule.name for rule in parse_denylist(with_bom)], ["rule-1"])
            with self.assertRaisesRegex(ValueError, r"line 1: invalid regex"):
                parse_denylist(bad)
        self.assertEqual([rule.name for rule in rules], ["rule-3", "rule-4"])

    def test_regexes_that_match_nothing_or_everything_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for text, message in (
                ("re:\n", "empty regex"),
                ("re:x*\n", "empty string"),
                ("re:a{99999999999999999999}\n", "invalid regex"),
            ):
                path = Path(tmp) / "d.txt"
                path.write_text(text, encoding="utf-8")
                with self.subTest(text=text), self.assertRaisesRegex(ValueError, message):
                    parse_denylist(path)

    def test_literals_ignore_case_and_regexes_are_honoured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
        hits = scan_text("has Secret-WORD here\nnothing to see\nticket-123 done\n", rules, path="notes.txt")
        self.assertEqual(rules_of(hits), [("rule-3", 1), ("rule-4", 3)])
        self.assertEqual({hit["path"] for hit in hits}, {"notes.txt"})

    def test_only_a_newline_ends_a_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
        hits = scan_text("one\x0b" + SECRET + "\x0btwo\r\nnext " + SECRET + "\r\n", rules)
        self.assertEqual(rules_of(hits), [("rule-3", 1), ("rule-3", 2)])


class BuiltinRuleTests(unittest.TestCase):
    def test_masking_works_when_a_rule_depends_on_earlier_text(self) -> None:
        rule = Rule("rule-1", re.compile(r"(?<=id=)DEMO[0-9]+"))
        hits = scan_text("x id=DEMO123 y", [rule])
        self.assertEqual([(hit["rule"], hit["excerpt"]) for hit in hits], [("rule-1", "x id=[rule-1] y")])

    def test_a_key_serialized_on_one_line_is_masked_whole(self) -> None:
        hits = scan_text(json.dumps({"key": PRIVATE_KEY_LIKE}))
        self.assertEqual([hit["rule"] for hit in hits], ["private_key"])
        self.assertIn("[private_key]", hits[0]["excerpt"])
        self.assertNotIn("ZmFrZQ==", hits[0]["excerpt"])

    def test_contact_details_credentials_and_home_paths(self) -> None:
        text = f"mail {EMAIL_LIKE}\nphone {PHONE_LIKE}\n" + "sk-" + "b" * 20 + "\n" + PERSONAL_PATH_LIKE + "\n"
        text += "-----BEGIN " + "PRIVATE KEY-----" + "\n"
        self.assertEqual(
            rules_of(scan_text(text)),
            [("email", 1), ("phone", 2), ("token", 3), ("personal_path", 4), ("private_key", 5)],
        )

    def test_placeholder_addresses_are_allowed_regardless_of_case(self) -> None:
        text = "write to " + "someone@" + "example.com" + " or " + "Someone@" + "EXAMPLE.COM" + "\n"
        self.assertEqual(scan_text(text), [])

    def test_path_forms_are_recognised(self) -> None:
        for text in ("C:" + "\\Users\\someone\\out.png", "c:" + "\\users\\someone\\out.png", "/Users/" + "李明/abc"):
            with self.subTest(text=text):
                hits = scan_text(text)
                self.assertTrue(any(hit["rule"] == "personal_path" for hit in hits), hits)
                self.assertNotIn("someone", json.dumps(hits, ensure_ascii=False))
                self.assertNotIn("李明", json.dumps(hits, ensure_ascii=False))

    def test_a_home_path_with_spaces_is_masked_whole(self) -> None:
        hits = scan_text("see /Users/" + "Jane Doe/secret.txt now")
        self.assertTrue(any(hit["rule"] == "personal_path" for hit in hits), hits)
        dumped = json.dumps(hits, ensure_ascii=False)
        self.assertNotIn("Jane", dumped)
        self.assertNotIn("secret", dumped)

    def test_a_json_cookie_field_is_found(self) -> None:
        hits = scan_text(json.dumps({"headers": {"Cookie": "session" + "=" + "abc"}}))
        self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)

    def test_a_key_body_line_never_shows_in_an_excerpt(self) -> None:
        begin = "-----BEGIN " + "RSA PRIVATE KEY-----"
        end = "-----END " + "RSA PRIVATE KEY-----"
        text = "\n".join([begin, "AAAA" * 3 + PHONE_LIKE + "BBBB" * 3, end])
        hits = scan_text(text)
        rules = [hit["rule"] for hit in hits]
        self.assertIn("private_key", rules)
        self.assertIn("phone", rules)
        for hit in hits:
            if hit["rule"] == "phone":
                self.assertEqual(hit["excerpt"], "[private_key]")
        self.assertNotIn("AAAA", json.dumps(hits))

    def test_a_rule_that_matches_the_empty_string_is_an_error(self) -> None:
        rule = Rule("rule-1", re.compile("(?=secret-word)"))
        with self.assertRaisesRegex(ValueError, "matches the empty string"):
            scan_text("secret-word", [rule])

    def test_clean_text_has_no_hits(self) -> None:
        self.assertEqual(scan_text("plain text\nwith 12345 numbers\nand /etc/hosts\n"), [])

    def test_excerpts_mask_every_match_on_the_line(self) -> None:
        line = "owner " + EMAIL_LIKE + " phone " + PHONE_LIKE
        hits = scan_text(line)
        self.assertEqual(rules_of(hits), [("email", 1), ("phone", 1)])
        for hit in hits:
            self.assertEqual(hit["excerpt"], "owner [email] phone [phone]")

    def test_the_excerpt_is_a_window_around_the_first_match(self) -> None:
        hit = scan_text("x" * 500 + " " + EMAIL_LIKE)[0]
        self.assertEqual(hit["excerpt"], "x" * 59 + " [email]")


class TreeTests(unittest.TestCase):
    def make_tree(self, root: Path) -> None:
        (root / "runs").mkdir(parents=True)
        (root / "sub" / "deep").mkdir(parents=True)
        (root / "b.png").write_bytes(b"\x89PNG secret-word\0")
        for relative in ("a.txt", "runs/out.txt", "sub/deep/c.txt"):
            (root / relative).write_text("keep secret-word here\n", encoding="utf-8")

    def paths(self, result: dict) -> list[str]:
        return [str(hit["path"]) for hit in result["hits"]]

    def test_tree_scan_is_ordered_and_lists_binary_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # The denylist lives outside the scanned tree: it names what it hunts.
            rules = rules_in(Path(tmp))
            root = Path(tmp) / "tree"
            self.make_tree(root)
            result = scan_tree(root, rules)
            excluded = scan_tree(root, rules, exclude=["runs"])
        self.assertEqual(self.paths(result), ["a.txt", "runs/out.txt", "sub/deep/c.txt"])
        self.assertEqual(result["notScanned"], [{"path": "b.png", "reason": "binary"}])
        self.assertEqual(self.paths(excluded), ["a.txt", "sub/deep/c.txt"])

    def test_generated_directories_are_never_walked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            self.make_tree(root)
            (root / ".venv" / "lib").mkdir(parents=True)
            (root / ".venv" / "lib" / "x.txt").write_text(SECRET + "\n", encoding="utf-8")
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertEqual(self.paths(result), ["a.txt", "runs/out.txt", "sub/deep/c.txt"])

    def test_a_link_to_a_directory_is_scanned_as_its_target_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            target = Path(tmp) / ("dir-" + EMAIL_LIKE)
            target.mkdir()
            os.symlink(target, root / "alias")
            (root / "a.txt").write_text("plain\n", encoding="utf-8")
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertEqual([(hit["path"], hit["rule"]) for hit in result["hits"]], [("alias", "email")])
        self.assertEqual(result["notScanned"], [])

    def test_file_names_are_scanned_and_masked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            (root / ("mail " + EMAIL_LIKE + ".txt")).write_text("plain\n", encoding="utf-8")
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertEqual(
            [(hit["path"], hit["rule"], hit["line"]) for hit in result["hits"]], [("mail [email]", "email", None)]
        )
        self.assertNotIn(EMAIL_LIKE, json.dumps(result))

    def test_paths_in_the_result_are_masked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            (root / (EMAIL_LIKE + ".png")).write_bytes(b"\x89PNG\0")
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertEqual(result["notScanned"], [{"path": "[email]", "reason": "binary"}])
        self.assertNotIn(EMAIL_LIKE, json.dumps(result))

    def test_a_nul_byte_anywhere_makes_a_file_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            (root / "pad.txt").write_bytes(b"a" * 8192 + b"\0")
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertEqual(result["notScanned"], [{"path": "pad.txt", "reason": "binary"}])

    def test_text_that_cannot_be_read_is_reported_not_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            root = Path(tmp) / "tree"
            root.mkdir()
            (root / "gbk.txt").write_bytes(("联系人 " + SECRET).encode("gb18030"))
            (root / "with-nul.txt").write_bytes(SECRET.encode() + b"\0rest")
            (root / "big.txt").write_bytes(b"x" * 2_000_001)
            result = scan_tree(root, rules)
        self.assertEqual(result["hits"], [])
        self.assertEqual(
            sorted((entry["path"], entry["reason"]) for entry in result["notScanned"]),
            [("big.txt", "too_large"), ("gbk.txt", "undecodable"), ("with-nul.txt", "binary")],
        )

    @unittest.skipIf(os.geteuid() == 0, "root reads anything")
    def test_unreadable_file_is_reported_not_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            locked = root / "locked.txt"
            locked.write_text(SECRET + "\n", encoding="utf-8")
            locked.chmod(0)
            try:
                result = scan_tree(root, rules_in(Path(tmp)))
            finally:
                locked.chmod(0o644)
        self.assertEqual(result["hits"], [])
        self.assertEqual(len(result["notScanned"]), 1)
        self.assertTrue(str(result["notScanned"][0]["reason"]).startswith("unreadable"))

    def test_a_link_named_like_a_skipped_directory_is_still_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            target = Path(tmp) / ("dir-" + EMAIL_LIKE)
            target.mkdir()
            os.symlink(target, root / "dist")
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertEqual([(hit["path"], hit["rule"]) for hit in result["hits"]], [("dist", "email")])

    def test_an_empty_directory_name_is_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            (root / EMAIL_LIKE).mkdir()
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertEqual(
            [(hit["path"], hit["rule"], hit["line"]) for hit in result["hits"]], [("[email]", "email", None)]
        )

    def test_a_worktree_git_file_at_the_root_is_not_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            (root / ".git").write_text("gitdir: " + "/Users/" + "alice/repo/.git/worktrees/x\n", encoding="utf-8")
            (root / "a.txt").write_text("plain\n", encoding="utf-8")
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertEqual((result["hits"], result["notScanned"]), ([], []))

    def test_a_bom_does_not_hide_the_first_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp), "re:^secret-word$\n")
            hits = scan_text("\ufeff" + SECRET + "\n", rules)
            self.assertEqual([(hit["rule"], hit["line"]) for hit in hits], [("rule-1", 1)])
            root = Path(tmp) / "tree"
            root.mkdir()
            (root / "bom.txt").write_bytes(b"\xef\xbb\xbf" + (SECRET + "\n").encode())
            result = scan_tree(root, rules)
            self.assertEqual([(hit["path"], hit["rule"]) for hit in result["hits"]], [("bom.txt", "rule-1")])

    def test_a_rule_named_like_its_placeholder_does_not_loop(self) -> None:
        hits = scan_text("a rule here", [Rule("rule-1", re.compile("rule"))])
        self.assertEqual([(hit["rule"], hit["excerpt"]) for hit in hits], [("rule-1", "a [rule-1] here")])

    def test_a_symlink_target_that_cannot_be_decoded_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            os.symlink(b"demo-\xff", os.fsencode(root / "alias"))
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertEqual(result["notScanned"], [{"path": "alias", "reason": "undecodable"}])

    def test_a_json_file_is_also_scanned_after_decoding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            payload = json.dumps({"log": "GET / HTTP/1.1\r\nCookie: " + "sid=" + "synthvalue\r\n"})
            (root / "log.json").write_text(payload, encoding="utf-8")
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertTrue(
            any(hit["rule"] == "token" and hit["path"] == "log.json" for hit in result["hits"]), result["hits"]
        )

    def test_a_nested_repository_is_reported_not_walked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            init_repo(root / "vendor")
            (root / "vendor" / ".git" / "HEAD").write_text(SECRET + "\n", encoding="utf-8")
            (root / "plugin").mkdir()
            # a submodule keeps a file where a repository keeps its directory
            (root / "plugin" / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
            (root / "a.txt").write_text("plain\n", encoding="utf-8")
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertEqual(result["hits"], [])
        self.assertEqual(
            sorted((entry["path"], entry["reason"]) for entry in result["notScanned"]),
            [("plugin/.git", "nested repository"), ("vendor/.git", "nested repository")],
        )

    def test_root_must_be_a_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "a.txt"
            plain.write_text(SECRET + "\n", encoding="utf-8")
            for bad in (Path(tmp) / "nope", plain):
                with self.subTest(root=bad), self.assertRaisesRegex(ValueError, "not a directory"):
                    scan_tree(bad, rules_in(Path(tmp)))

    def test_special_files_are_never_opened(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("no FIFOs on this platform")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tree"
            root.mkdir()
            os.mkfifo(root / "pipe")
            os.symlink("/dev/zero", root / "zero.img")
            (root / "a.txt").write_text(SECRET + "\n", encoding="utf-8")
            result = scan_tree(root, rules_in(Path(tmp)))
        self.assertEqual(self.paths(result), ["a.txt"])

    def test_a_symlink_is_not_followed_but_its_target_text_is_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside.txt"
            outside.write_text(SECRET + "\n", encoding="utf-8")
            root = Path(tmp) / "tree"
            root.mkdir()
            os.symlink(outside, root / "alias.txt")
            os.symlink(PERSONAL_PATH_LIKE + "/secret.txt", root / "pointer")
            result = scan_tree(root, rules_in(Path(tmp)))
        found = [(str(hit["path"]), str(hit["rule"])) for hit in result["hits"]]
        self.assertIn(("pointer", "personal_path"), found)
        self.assertNotIn(("alias.txt", "rule-3"), found)


def init_repo(root: Path) -> None:
    """A repository holding one commit: where every history test starts."""
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "notes.txt").write_text("first version\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "base")


class HistoryTests(unittest.TestCase):
    def test_removed_content_and_commit_messages_are_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            root = Path(tmp) / "repo"
            init_repo(root)
            (root / "notes.txt").write_text("first version " + SECRET + "\n", encoding="utf-8")
            git(root, "commit", "-q", "-am", "add " + SECRET)
            (root / "notes.txt").write_text("cleaned version\n", encoding="utf-8")
            git(root, "commit", "-q", "-am", "clean notes")
            tree = scan_tree(root, rules)
            history = scan_history(root, rules)
        self.assertEqual((tree["hits"], tree["notScanned"]), ([], []))
        self.assertEqual(len({hit["commit"] for hit in history["hits"]}), 2)
        self.assertEqual(len(history["hits"]), 3)
        self.assertTrue(all(hit["rule"] == "rule-3" for hit in history["hits"]))
        self.assertTrue(all(SECRET not in str(hit["excerpt"]) for hit in history["hits"]))
        # messages first (each commit's own line), then diffs newest first
        self.assertEqual(
            [(hit["path"], hit["line"], hit["excerpt"]) for hit in history["hits"]],
            [
                (None, 1, "add [rule-3]"),
                ("notes.txt", 1, "first version [rule-3]"),
                ("notes.txt", 1, "first version [rule-3]"),
            ],
        )

    def test_a_hit_names_the_file_and_the_line_as_they_stood_in_the_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            root = Path(tmp) / "repo"
            init_repo(root)
            name = "my notes 笔记.md"
            (root / name).write_text("one\ntwo\n" + SECRET + "\nfour\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "add notes")
            (root / name).unlink()
            git(root, "commit", "-q", "-am", "drop notes")
            history = scan_history(root, rules)
        self.assertEqual([(hit["path"], hit["line"]) for hit in history["hits"]], [(name, 3), (name, 3)])

    def test_a_message_that_quotes_a_patch_is_still_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            root = Path(tmp) / "repo"
            init_repo(root)
            quoted = [
                "diff --git a/notes.txt b/notes.txt",
                "@@ -1 +1 @@",
                "+++ b/notes.txt",
                "+ see " + SECRET,
                "and " + SECRET + " again",
            ]
            git(root, "commit", "-q", "--allow-empty", *(part for text in quoted for part in ("-m", text)))
            history = scan_history(root, rules)
        self.assertEqual(
            [(hit["line"], hit["excerpt"]) for hit in history["hits"]],
            [(7, "+ see [rule-3]"), (9, "and [rule-3] again")],
        )

    def test_a_message_line_that_looks_like_a_file_header_is_still_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            root = Path(tmp) / "repo"
            init_repo(root)
            git(
                root,
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "quoted patch",
                "-m",
                "diff --git a/x b/x",
                "-m",
                "--- " + SECRET,
            )
            history = scan_history(root, rules)
        self.assertEqual(
            [(hit["path"], hit["line"], hit["excerpt"]) for hit in history["hits"]], [(None, 5, "--- [rule-3]")]
        )

    def test_lines_that_cannot_be_decoded_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            root = Path(tmp) / "repo"
            init_repo(root)
            (root / "latin.txt").write_bytes(b"caf\xe9 " + SECRET.encode() + b"\n")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "latin notes")
            head = git(root, "rev-parse", "--short=12", "HEAD")
            history = scan_history(root, rules)
        self.assertEqual(
            [(entry["reason"], entry["commit"]) for entry in history["notScanned"]], [("undecodable", head)]
        )
        self.assertEqual(
            [(hit["path"], hit["line"], hit["rule"]) for hit in history["hits"]], [("latin.txt", 1, "rule-3")]
        )

    def test_a_shallow_clone_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            origin = Path(tmp) / "origin"
            init_repo(origin)
            (origin / "notes.txt").write_text(SECRET + "\n", encoding="utf-8")
            git(origin, "commit", "-q", "-am", "second")
            shallow = Path(tmp) / "shallow"
            clone = subprocess.run(
                ["git", "clone", "-q", "--depth", "1", origin.as_uri(), str(shallow)], capture_output=True, text=True
            )
            self.assertEqual(clone.returncode, 0, clone.stderr)
            with self.assertRaisesRegex(ValueError, "shallow clone"):
                scan_history(shallow, rules)

    def test_a_renamed_file_is_scanned_by_its_new_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp), "re:^secret\\.txt$\n")
            root = Path(tmp) / "repo"
            init_repo(root)
            (root / "old.txt").write_text("x\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "add old")
            git(root, "mv", "old.txt", "secret.txt")
            git(root, "commit", "-q", "-m", "rename")
            history = scan_history(root, rules)
        self.assertTrue(any(hit["line"] is None and hit["rule"] == "rule-1" for hit in history["hits"]))

    def test_an_anchored_rule_does_not_reappear_in_a_diff_header_excerpt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp), "re:^secret-directory/\n")
            root = Path(tmp) / "repo"
            init_repo(root)
            (root / "secret-directory").mkdir()
            (root / "secret-directory" / "notes.txt").write_text("x\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "add dir")
            history = scan_history(root, rules)
        dumped = json.dumps(history["hits"])
        self.assertNotIn("secret-directory", dumped)
        self.assertTrue(
            any(hit["path"] == "[rule-1]notes.txt" and hit["rule"] == "rule-1" for hit in history["hits"]),
            history["hits"],
        )

    def test_an_empty_file_is_scanned_by_its_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp), "re:^secret\\.txt$\n")
            root = Path(tmp) / "repo"
            init_repo(root)
            (root / "secret.txt").write_text("", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "add empty")
            history = scan_history(root, rules)
        self.assertTrue(any(hit["rule"] == "rule-1" for hit in history["hits"]))

    def test_a_bom_after_a_diff_prefix_does_not_hide_the_first_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp), "re:^secret-word$\n")
            root = Path(tmp) / "repo"
            init_repo(root)
            (root / "bom.txt").write_bytes(b"\xef\xbb\xbf" + (SECRET + "\n").encode())
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "bom")
            history = scan_history(root, rules)
        self.assertTrue(
            any(hit["path"] == "bom.txt" and hit["rule"] == "rule-1" for hit in history["hits"]), history["hits"]
        )

    def test_git_config_cannot_hide_the_root_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            root = Path(tmp) / "repo"
            root.mkdir()
            git(root, "init", "-q", "-b", "main")
            (root / "notes.txt").write_text("first " + SECRET + "\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "base")
            hidden = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "log.showRoot", "GIT_CONFIG_VALUE_0": "false"}
            with mock.patch.dict(os.environ, hidden):
                history = scan_history(root, rules)
        self.assertEqual([hit["rule"] for hit in history["hits"]], ["rule-3"])

    def test_history_scans_the_bare_file_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp), "re:^notes\\.txt$\n")
            root = Path(tmp) / "repo"
            init_repo(root)
            history = scan_history(root, rules)
        names = [(hit["path"], hit["line"], hit["rule"]) for hit in history["hits"]]
        self.assertIn(("[rule-1]", None, "rule-1"), names)

    def test_crlf_content_matches_anchored_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp), "re:^secret-word$\n")
            root = Path(tmp) / "repo"
            init_repo(root)
            (root / "crlf.txt").write_bytes(b"line one\r\n" + SECRET.encode() + b"\r\n")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "crlf")
            history = scan_history(root, rules)
        self.assertTrue(any(hit["path"] == "crlf.txt" and hit["rule"] == "rule-1" for hit in history["hits"]))

    def test_changes_brought_by_a_merge_are_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            root = Path(tmp) / "repo"
            init_repo(root)
            git(root, "checkout", "-q", "-b", "feature")
            (root / "feature.txt").write_text(SECRET + "\n", encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "feature")
            git(root, "checkout", "-q", "main")
            git(root, "merge", "--no-ff", "-q", "-m", "merge feature", "feature")
            merge_commit = git(root, "rev-parse", "--short=12", "HEAD")
            (root / "feature.txt").unlink()
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", "remove")
            history = scan_history(root, rules)
        self.assertIn(merge_commit, {hit["commit"] for hit in history["hits"]})

    def test_binary_diffs_are_listed_not_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            root = Path(tmp) / "repo"
            init_repo(root)
            (root / "logo.png").write_bytes(b"\x89PNG\x00\x01")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "logo")
            logo = git(root, "rev-parse", "--short=12", "HEAD")
            (root / "logo.png").write_bytes(b"\x89PNG\x00\x02")
            git(root, "commit", "-q", "-am", "new logo")
            new_logo = git(root, "rev-parse", "--short=12", "HEAD")
            history = scan_history(root, rules)
        self.assertEqual(history["hits"], [])
        # adding a file is a diff against nothing, so it is listed as well
        self.assertEqual(
            [(entry["commit"], entry["path"], entry["reason"]) for entry in history["notScanned"]],
            [(new_logo, "logo.png", "binary diff"), (logo, "logo.png", "binary diff")],
        )

    def test_the_environment_cannot_redirect_git_to_another_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp))
            other = Path(tmp) / "other"
            init_repo(other)
            (other / "notes.txt").write_text(SECRET + "\n", encoding="utf-8")
            git(other, "commit", "-q", "-am", "secret elsewhere")
            target = Path(tmp) / "target"
            init_repo(target)
            with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git")}):
                history = scan_history(target, rules)
        self.assertEqual(history["hits"], [])

    def test_a_directory_without_history_is_an_error_not_a_clean_result(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plain"
            root.mkdir()
            with self.assertRaisesRegex(ValueError, "git log failed"):
                scan_history(root, rules_in(Path(tmp)))

    def test_repository_self_scan_is_clean(self) -> None:
        result = scan_tree(REPO_ROOT)
        self.assertEqual((result["hits"], result["notScanned"]), ([], []))


class MainTests(unittest.TestCase):
    def test_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            denylist = Path(tmp) / "deny.txt"
            denylist.write_text(SECRET + "\n", encoding="utf-8")
            root = Path(tmp) / "tree"
            root.mkdir()
            args = ("leak-scan", str(root), "--denylist", str(denylist))
            self.assertEqual(run_cli(*args)[0], 0)
            (root / "notes.txt").write_text("a " + SECRET + "\n", encoding="utf-8")
            (root / "runs").mkdir()
            (root / "runs" / "notes.txt").write_text("a " + SECRET + "\n", encoding="utf-8")
            self.assertEqual(run_cli(*args, "--exclude", "runs")[0], 1)
            (root / "notes.txt").unlink()
            shutil.rmtree(root / "runs")
            (root / "utf16.txt").write_bytes(SECRET.encode("utf-16"))
            self.assertEqual(run_cli(*args)[0], 1)
            self.assertEqual(run_cli("leak-scan", str(Path(tmp) / "nope"))[0], 2)
            self.assertEqual(run_cli("leak-scan", str(root), "--history")[0], 2)

    def test_cli_history_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            denylist = Path(tmp) / "deny.txt"
            denylist.write_text(SECRET + "\n", encoding="utf-8")
            root = Path(tmp) / "repo"
            init_repo(root)
            args = ("leak-scan", str(root), "--denylist", str(denylist), "--history")
            clean = run_cli(*args)
            git(root, "commit", "-q", "--allow-empty", "-m", "restore " + SECRET)
            latest = git(root, "rev-parse", "--short=12", "HEAD")
            dirty = run_cli(*args)
        self.assertEqual((clean[0], dirty[0]), (0, 1))
        self.assertEqual(dirty[1].count('"rule": "rule-1"'), 1)
        self.assertIn('"commit": "' + latest + '"', dirty[1])

    def test_cli_reports_every_hit_and_what_it_could_not_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            denylist = Path(tmp) / "deny.txt"
            denylist.write_text(SECRET + "\n", encoding="utf-8")
            root = Path(tmp) / "tree"
            root.mkdir()
            for name in ("a.txt", "b.txt"):
                (root / name).write_text(SECRET + "\n", encoding="utf-8")
            (root / "latin1.txt").write_bytes(SECRET.encode("latin-1") + b" caf\xe9")
            code, output = run_cli("leak-scan", str(root), "--denylist", str(denylist))
            missing, error = run_cli("leak-scan", str(Path(tmp) / "nope"))
        self.assertEqual(code, 1)
        self.assertEqual(output.count('"rule": "rule-1"'), 2)
        self.assertIn('"reason": "undecodable"', output)
        self.assertNotIn(SECRET, output)
        self.assertEqual((missing, error.count('"error"')), (2, 1))


class RoundFiveRegressionTests(unittest.TestCase):
    def test_a_home_path_with_spaces_and_no_trailing_slash_is_masked_whole(self) -> None:
        hits = scan_text("author: " + "/" + "Users/" + "Jane Doe")
        dumped = json.dumps(hits, ensure_ascii=False)
        self.assertTrue(any(hit["rule"] == "personal_path" for hit in hits), hits)
        self.assertNotIn("Jane", dumped)
        self.assertNotIn("Doe", dumped)

    def test_a_sk_token_needs_a_word_boundary(self) -> None:
        self.assertEqual(scan_text("task-" + "0123456789abcdef"), [])

    def test_quoted_cookie_values_are_found(self) -> None:
        hits = scan_text("Cookie: " + "sid" + "=" + chr(34) + "abc123" + chr(34))
        self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
        self.assertEqual(hits[0]["excerpt"], "[token]")

    def test_an_invalid_denylist_regex_does_not_echo_the_expression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deny.txt"
            path.write_text("re:(?P<secret-platform>abc)\n", encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                parse_denylist(path)
        self.assertEqual(str(caught.exception), "line 1: invalid regex")
        self.assertNotIn("secret-platform", str(caught.exception))

    def test_a_not_scanned_path_is_masked_component_by_component(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp), "re:^secret-dir$\n")
            root = Path(tmp) / "root"
            root.mkdir()
            (root / "secret-dir").mkdir()
            (root / "secret-dir" / "p.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
            result = scan_tree(root, rules)
        self.assertTrue(any(entry["reason"] == "binary" for entry in result["notScanned"]), result)
        self.assertNotIn("secret-dir", json.dumps(result["notScanned"]))

    def test_a_jsonl_record_with_a_line_separator_still_parses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            record = json.dumps({"note": "a\u2028b", "cookie": "sid" + "=" + "abc"})
            (root / "log.jsonl").write_text(record + "\n", encoding="utf-8")
            hits = scan_tree(root)["hits"]
        self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)

    def test_a_structured_json_cookie_is_found_after_decoding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            (root / "d.json").write_text(json.dumps({"headers": {"Cookie": "session" + "=" + "abc"}}), encoding="utf-8")
            hits = scan_tree(root)["hits"]
        self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
        self.assertNotIn("session", json.dumps(hits))


class RegressionSixTests(unittest.TestCase):
    def test_a_later_quoted_cookie_value_is_found(self) -> None:
        text = "Cookie: " + "a" + "=" + "one; " + "sid" + "=" + chr(34) + "abc123" + chr(34)
        hits = scan_text(text)
        self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
        self.assertNotIn("abc123", json.dumps(hits))

    def test_an_empty_cookie_value_does_not_hide_a_later_cookie(self) -> None:
        text = "Cookie: " + "sid" + "=" + chr(34) + chr(34) + "; token=" + "abc123"
        hits = scan_text(text)
        self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
        self.assertNotIn("abc123", json.dumps(hits))

    def test_a_structured_cookie_value_does_not_leak_in_another_rules_excerpt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            value = "sid" + "=SECRETVAL; user=" + EMAIL_LIKE
            (root / "d.json").write_text(json.dumps({"Cookie": value}), encoding="utf-8")
            hits = scan_tree(root)["hits"]
        dumped = json.dumps(hits)
        self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
        self.assertNotIn("SECRETVAL", dumped)
        self.assertNotIn(EMAIL_LIKE, dumped)

    def test_a_rule_for_raw_json_syntax_is_still_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp), r're:"score":\s*\d+' + "\n")
            root = Path(tmp) / "root"
            root.mkdir()
            (root / "s.json").write_text('{"score": 77}', encoding="utf-8")
            hits = scan_tree(root, rules)["hits"]
        raw = [hit for hit in hits if hit["rule"] == "rule-1"]
        self.assertTrue(raw, hits)
        self.assertEqual(raw[0]["excerpt"], "[json]")

    def test_an_overwritten_duplicate_json_key_is_still_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            (root / "dup.json").write_text('{"mail": "' + EMAIL_LIKE + '", "mail": "safe"}', encoding="utf-8")
            hits = scan_tree(root)["hits"]
        self.assertTrue(any(hit["rule"] == "email" for hit in hits), hits)
        self.assertNotIn(EMAIL_LIKE, json.dumps(hits))

    def test_a_number_literal_keeps_its_digits_in_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rules = rules_in(Path(tmp), "9007199254740993\n")
            root = Path(tmp) / "root"
            root.mkdir()
            (root / "num.json").write_text('{"x": 9007199254740993.0}', encoding="utf-8")
            hits = scan_tree(root, rules)["hits"]
        self.assertTrue(any(hit["rule"] == "rule-1" for hit in hits), hits)

    def test_one_bad_jsonl_record_does_not_hide_the_others(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            good = '{"s": "person\\u0040corp.example"}'
            (root / "x.jsonl").write_text(good + "\n{\n", encoding="utf-8")
            hits = scan_tree(root)["hits"]
        email_hits = [hit for hit in hits if hit["rule"] == "email"]
        self.assertTrue(email_hits, hits)
        self.assertEqual(email_hits[0]["line"], 1)


class R3LeakscanTests(unittest.TestCase):
    def test_structured_cookie_shapes_are_found_raw_and_decoded(self) -> None:
        token = "synthetic" + "TokenXY"
        payloads = [
            {"Cookie": {"sid": token}},
            {"Set-Cookie": [["sid=" + token]]},
            {"headers": [["Cookie", "sid=" + token]]},
        ]
        for payload in payloads:
            with self.subTest(payload=list(payload)):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp) / "root"
                    root.mkdir()
                    (root / "d.json").write_text(json.dumps(payload), encoding="utf-8")
                    hits = scan_tree(root)["hits"]
                self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
                self.assertNotIn(token, json.dumps(hits))

    def test_placeholder_only_cookie_json_is_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            payload = {"Cookie": {"sid": "[TOKEN]"}, "headers": [["Cookie", "[TOKEN]"]]}
            (root / "d.json").write_text(json.dumps(payload), encoding="utf-8")
            hits = scan_tree(root)["hits"]
        self.assertEqual(hits, [])

    def test_a_legal_rubric_hash_with_phone_like_digits_is_clean(self) -> None:
        from clinic_eval.rubric import parse_rubric
        from helpers import rubric_document

        document = rubric_document(version=166)
        rubric = parse_rubric(document)
        document = {**document, "frozen": True, "hash": rubric.hash}
        self.assertIsNotNone(re.search(r"139\d{8}", rubric.hash))
        dump = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        self.assertEqual(scan_text(dump), [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            (root / "rubric.json").write_text(dump, encoding="utf-8")
            hits = scan_tree(root)["hits"]
        self.assertEqual(hits, [])
        self.assertTrue(scan_text('{"hash": "' + "139" + "00138000" + '"}'))
        bad = '{"hash": "' + "a" * 64 + '", "note": "' + "139" + "00138000" + '"}'
        self.assertTrue(scan_text(bad))
        phone_digits = "139" + "33201048"
        self.assertIn(phone_digits, rubric.hash)
        rule = [Rule("rule-1", re.compile(re.escape(phone_digits)))]
        hits = scan_text(dump, rule)
        self.assertTrue(any(hit["rule"] == "rule-1" for hit in hits), hits)
        self.assertFalse(any(hit["rule"] == "phone" for hit in hits), hits)


class R4LeakscanTests(unittest.TestCase):
    def test_structured_cookie_shapes_produce_token_hits(self) -> None:
        token = "synthetic" + "TokenXY"
        padded = "demo" + "VALUE="
        payloads = [
            {"Cookie": padded},
            {"Cookie": {"sid": padded}},
            {"Cookie": "demoVALUE"},
            {"Cookie": 123},
            {"Cookie": [["demo" + "VALUE"]]},
            {"headers": [["Cookie", "demo" + "VALUE"]]},
            {"headers": ["Cookie", token]},
            {"headers": {"name": "Cookie", "value": token}},
            {"headers": [{"name": "Cookie", "value": True}]},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp) / "root"
                    root.mkdir()
                    (root / "d.json").write_text(json.dumps(payload), encoding="utf-8")
                    hits = scan_tree(root)["hits"]
                dumped = json.dumps(hits)
                self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
                self.assertNotIn(padded, dumped)
                self.assertNotIn(token, dumped)
                self.assertNotIn("demoVALUE", dumped)
                self.assertTrue(all(hit["excerpt"] in ("[json]",) for hit in hits), hits)

    def test_cookie_value_does_not_leak_through_another_rules_excerpt(self) -> None:
        token = "synthetic" + "TokenXY"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            payload = {"Cookie": {"sid": token}, "note": EMAIL_LIKE}
            (root / "d.json").write_text(json.dumps(payload), encoding="utf-8")
            hits = scan_tree(root)["hits"]
        dumped = json.dumps(hits)
        self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
        self.assertTrue(any(hit["rule"] == "email" for hit in hits), hits)
        self.assertNotIn(token, dumped)
        self.assertNotIn(EMAIL_LIKE, dumped)

    def test_special_fields_still_scan_siblings_duplicates_and_denylist(self) -> None:
        token = "synthetic" + "TokenXY"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            rules = [Rule("rule-1", re.compile("forbiddenTerm"))]
            doc = '{"headers": [["Cookie", "' + token + '"], "\u0066orbiddenTerm"]}'
            (root / "a.json").write_text(doc, encoding="utf-8")
            hits = scan_tree(root, rules)["hits"]
            self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
            self.assertTrue(any(hit["rule"] == "rule-1" for hit in hits), hits)
            self.assertNotIn(token, json.dumps(hits))

            dup = '{"Cookie": {"sid": "' + token + '"}, "Cookie": null}'
            (root / "a.json").write_text(dup, encoding="utf-8")
            hits = scan_tree(root, rules)["hits"]
            self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
            self.assertNotIn(token, json.dumps(hits))

            escaped_hash = "\u0061" + "a" * 63
            hash_doc = '{"hash": "' + escaped_hash + '"}'
            hash_rule = [Rule("rule-1", re.compile("a" * 64))]
            (root / "a.json").write_text(hash_doc, encoding="utf-8")
            hits = scan_tree(root, hash_rule)["hits"]
            self.assertTrue(any(hit["rule"] == "rule-1" for hit in hits), hits)
            self.assertFalse(any(hit["rule"] == "phone" for hit in hits), hits)


class R4HistoryJsonTests(unittest.TestCase):
    def _deleted_json_repo(self, payload: str) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            init_repo(root)
            (root / "data.json").write_text(payload, encoding="utf-8")
            git(root, "add", ".")
            git(root, "commit", "-q", "-m", "add json")
            (root / "data.json").unlink()
            git(root, "commit", "-q", "-am", "remove json")
            return scan_history(root)
        return {}

    def test_deleted_compact_json_cookie_is_found_without_exposing_value(self) -> None:
        token = "demo" + "VALUE"
        payload = json.dumps({"Cookie": {"sid": token}, "note": EMAIL_LIKE})
        history = self._deleted_json_repo(payload)
        hits = history["hits"]
        dumped = json.dumps(hits)
        self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
        self.assertNotIn(token, dumped)
        self.assertNotIn(EMAIL_LIKE, dumped)
        self.assertTrue(all(hit["excerpt"] in ("[json]",) for hit in hits if hit["path"] == "data.json"), hits)

    def test_deleted_pretty_json_cookie_is_found_via_commit_blob(self) -> None:
        token = "demo" + "VALUE"
        payload = json.dumps({"Cookie": {"sid": token}}, indent=2) + "\n"
        history = self._deleted_json_repo(payload)
        hits = history["hits"]
        self.assertTrue(any(hit["rule"] == "token" for hit in hits), hits)
        self.assertNotIn(token, json.dumps(hits))


if __name__ == "__main__":
    unittest.main()
