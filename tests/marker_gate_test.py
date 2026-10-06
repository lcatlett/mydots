"""Tests for bin/marker-gate.

Fixtures in tests/fixtures/marker-gate are unified diffs holding a neutral
{{marker}} placeholder; each test substitutes the sample of every pattern in the
patterns file under test, so no private marker is ever stored in this repository.
Expectation comes from the fixture name:

    deny-content-*   refused for every pattern that scans content
    deny-path-*      refused for every pattern that scans paths
    deny-unchecked-* refused because the diff leaves the file's content out
    allow-*          passes silently for every pattern

A deny fixture's first line, `# expect: <location>`, is where the hit must be
reported. The handler is executed directly, as git and prek do, so its shebang
and executable bit are under test too.

DELIVERIES and PUSHES are the table of ways git hands content to the gate:
each row builds a real repository change from the same runtime samples and
expects the hit at a location. PrekPushTest pushes through the repository's
own prek.toml and hook wiring into a local bare repository.

Patterns under test default to the neutral fixture file; point
MARKER_GATE_TEST_PATTERNS at the private file to prove the real list.
"""

import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "marker-gate"
FIXTURES = ROOT / "tests" / "fixtures" / "marker-gate"
PATTERNS = Path(os.environ.get("MARKER_GATE_TEST_PATTERNS", FIXTURES / "patterns.toml"))
PLACEHOLDER = "{{marker}}"
UNCHECKED = "content not in diff"
ZERO_OID = "0" * 40

GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


def load_patterns() -> list[dict[str, Any]]:
    with PATTERNS.open("rb") as handle:
        return tomllib.load(handle).get("pattern", [])


def scans(pattern: dict[str, Any], where: str) -> bool:
    return where in pattern.get("where", ["content", "path"])


def dump_patterns(path: Path, patterns: list[dict[str, Any]], allow: list[dict[str, str]]) -> Path:
    """Write a patterns file; JSON string escaping is valid TOML basic-string escaping."""
    lines = [
        "allow = [",
        *(
            "  { " + ", ".join(f"{key} = {json.dumps(value)}" for key, value in entry.items()) + " },"
            for entry in allow
        ),
        "]",
    ]
    for pattern in patterns:
        lines.append("[[pattern]]")
        lines.extend(f"{key} = {json.dumps(value)}" for key, value in pattern.items())
    path.write_text("\n".join(lines) + "\n")
    return path


class GateRunner(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.patterns = load_patterns()

    def gate(
        self,
        *args: str,
        patterns: Path = PATTERNS,
        stdin: str | bytes | None = None,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Bytes in and out: text mode would turn a CR inside a line into a line break."""
        result = subprocess.run(
            [str(SCRIPT), "--patterns", str(patterns), *args],
            input=stdin.encode() if isinstance(stdin, str) else stdin,
            cwd=cwd or self.scratch,
            env=env or GIT_ENV,
            capture_output=True,
            check=False,
        )
        return subprocess.CompletedProcess(
            result.args,
            result.returncode,
            result.stdout.decode("utf-8", "replace"),
            result.stderr.decode("utf-8", "replace"),
        )

    def first(self, where: str) -> dict[str, Any]:
        return next(pattern for pattern in self.patterns if scans(pattern, where))


class FixtureTableTest(GateRunner):
    def test_patterns_under_test_cover_content_and_paths(self) -> None:
        self.assertTrue(any(scans(pattern, "content") for pattern in self.patterns))
        self.assertTrue(any(scans(pattern, "path") for pattern in self.patterns))

    def test_fixtures(self) -> None:
        fixtures = sorted(FIXTURES.glob("*.diff"))
        self.assertTrue(fixtures)
        for fixture in fixtures:
            name = fixture.stem
            template = fixture.read_text()
            if name.startswith(("allow-", "deny-unchecked-")):
                applicable = self.patterns
            elif name.startswith("deny-content-"):
                applicable = [pattern for pattern in self.patterns if scans(pattern, "content")]
            elif name.startswith("deny-path-"):
                applicable = [pattern for pattern in self.patterns if scans(pattern, "path")]
            else:
                self.fail(f"{name}: fixture name has no expectation prefix")

            for pattern in applicable:
                with self.subTest(fixture=name, pattern=pattern["id"]):
                    diff = template.replace(PLACEHOLDER, pattern["sample"])
                    result = self.gate("diff", "-", stdin=diff)
                    if name.startswith("allow-"):
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertEqual(result.stdout + result.stderr, "")
                    else:
                        location = diff.splitlines()[0].removeprefix("# expect: ")
                        finding = UNCHECKED if name.startswith("deny-unchecked-") else pattern["id"]
                        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                        self.assertIn(f"{location}: {finding}", result.stdout)
                        self.assertIn("refused", result.stderr)


class PatternsFileTest(GateRunner):
    def test_missing_patterns_file_fails_closed(self) -> None:
        result = self.gate("diff", "-", stdin="", patterns=self.scratch / "absent.toml")

        self.assertEqual(result.returncode, 2)
        self.assertIn("patterns file not found", result.stderr)

    def test_empty_patterns_file_is_a_deliberate_pass(self) -> None:
        empty = self.scratch / "empty.toml"
        empty.write_text("")
        diff = (FIXTURES / "deny-content-new-file.diff").read_text()

        result = self.gate("diff", "-", stdin=diff, patterns=empty)

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_invalid_patterns_files_are_rejected(self) -> None:
        good = {"id": "x", "regex": "zz", "sample": "zz"}
        cases: dict[str, tuple[list[dict[str, Any]], list[dict[str, str]], str]] = {
            "sample-misses": ([{**good, "sample": "nope"}], [], "does not match its own sample"),
            "bad-regex": ([{**good, "regex": "("}], [], "does not compile"),
            "bad-where": ([{**good, "where": ["commit"]}], [], "'where'"),
            "duplicate-id": ([good, good], [], "duplicate pattern ids"),
            "unknown-key": ([{**good, "flags": "i"}], [], "unknown keys"),
            "allow-no-reason": ([good], [{"path": "a", "pattern": "x"}], "'reason'"),
            "allow-blank-reason": (
                [good],
                [{"path": "a", "pattern": "x", "reason": " "}],
                "'reason'",
            ),
            "allow-unknown-pattern": (
                [good],
                [{"path": "a", "pattern": "y", "reason": "r"}],
                "unknown pattern 'y'",
            ),
        }
        for name, (patterns, allow, message) in cases.items():
            with self.subTest(name):
                path = dump_patterns(self.scratch / f"{name}.toml", patterns, allow)
                result = self.gate("diff", "-", stdin="", patterns=path)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)

    def test_allow_after_first_pattern_table_is_rejected_not_ignored(self) -> None:
        path = self.scratch / "misplaced.toml"
        path.write_text(
            '[[pattern]]\nid = "x"\nregex = "zz"\nsample = "zz"\n'
            'allow = [{ path = "a", pattern = "x", reason = "r" }]\n'
        )

        result = self.gate("diff", "-", stdin="", patterns=path)

        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown keys ['allow']", result.stderr)


class GitRepoTest(GateRunner):
    def setUp(self) -> None:
        super().setUp()
        self.content = self.first("content")["sample"]
        self.path = self.first("path")["sample"]
        self.fresh_repo("repo")

    def fresh_repo(self, name: str) -> None:
        self.repo = self.scratch / name
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commit_file("README.md", "clean\n", "initial")

    def git(self, *args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgSign=false", *args],
            cwd=self.repo,
            env=env or GIT_ENV,
            text=True,
            capture_output=True,
            check=check,
        ).stdout.strip()

    def write(self, path: str, data: str | bytes) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data.encode() if isinstance(data, str) else data)

    def commit_file(self, path: str, text: str | bytes, message: str) -> str:
        self.write(path, text)
        self.git("add", "--", path)
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def run_in_repo(self, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return self.gate(*args, cwd=self.repo, **kwargs)

    def push_updates(self, *updates: str, remote: str = "origin", **kwargs: Any):
        """Run the gate as git runs a pre-push hook: remote and URL as arguments,
        updates on stdin."""
        stdin = "".join(f"{update}\n" for update in updates)
        return self.run_in_repo("push", remote, "../remote.git", stdin=stdin, **kwargs)

    def push(self, from_ref: str | None, to_ref: str, branch: str = "refs/heads/main"):
        return self.push_updates(f"refs/heads/main {to_ref} {branch} {from_ref or ZERO_OID}")


class StagedTest(GitRepoTest):
    def test_refuses_marker_in_staged_line_with_path_and_line(self) -> None:
        self.write("notes.md", f"one\ntwo {self.content}\n")
        self.git("add", "notes.md")

        result = self.run_in_repo("staged")

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"notes.md:2: {self.first('content')['id']}: ", result.stdout)

    def test_refuses_marker_in_staged_path(self) -> None:
        self.write(self.path, "clean\n")
        self.git("add", "--", self.path)

        result = self.run_in_repo("staged")

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{self.path}: {self.first('path')['id']} (path)", result.stdout)

    def test_reads_paths_correctly_whatever_the_diff_prefix_config(self) -> None:
        for setting in ("diff.noprefix", "diff.mnemonicPrefix"):
            with self.subTest(setting):
                self.git("config", setting, "true")
                self.write(self.path, f"{self.content}\n")
                self.git("add", "--", self.path)

                staged = self.run_in_repo("staged")
                head = self.git("rev-parse", "HEAD")
                self.git("commit", "-q", "-m", "hit")
                history = self.run_in_repo("history", "--", f"{head}..HEAD")
                self.git("reset", "-q", "--hard", head)
                self.git("config", "--unset", setting)

                self.assertIn(f"\n{self.path}: ", "\n" + staged.stdout)
                self.assertIn(f"{self.path}:1: ", staged.stdout)
                self.assertIn(f" {self.path}:1: ", history.stdout)

    def test_passes_clean_change_and_ignores_unstaged_marker(self) -> None:
        self.write("README.md", "still clean\n")
        self.git("add", "README.md")
        self.write("README.md", f"{self.content}\n")

        result = self.run_in_repo("staged")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_allows_deleting_a_file_that_holds_markers(self) -> None:
        self.commit_file(self.path, f"{self.content}\n", "add")
        self.git("rm", "-q", "--", self.path)

        result = self.run_in_repo("staged")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_allow_entry_exempts_only_its_exact_path_and_pattern(self) -> None:
        pattern = self.first("content")
        allowed = dump_patterns(
            self.scratch / "allowed.toml",
            self.patterns,
            [{"path": "docs/ids.md", "pattern": pattern["id"], "reason": "documents the format"}],
        )
        self.write("docs/ids.md", f"{self.content}\n")
        self.write("docs/other.md", f"{self.content}\n")
        self.git("add", "docs")

        result = self.run_in_repo("staged", patterns=allowed)

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"docs/other.md:1: {pattern['id']}", result.stdout)
        self.assertNotIn("docs/ids.md", result.stdout)


class PushTest(GitRepoTest):
    def test_refuses_marker_added_then_removed_inside_the_pushed_range(self) -> None:
        base = self.git("rev-parse", "HEAD")
        added = self.commit_file("notes.md", f"{self.content}\n", "add notes")
        self.commit_file("notes.md", "clean\n", "clean notes")

        result = self.push(base, self.git("rev-parse", "HEAD"))

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{added[:12]} notes.md:1: ", result.stdout)

    def test_refuses_marker_in_commit_message(self) -> None:
        base = self.git("rev-parse", "HEAD")
        sha = self.commit_file("a.txt", "clean\n", f"fix\n\nsee {self.content}")

        result = self.push(base, sha)

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{sha[:12]} message:3: {self.first('content')['id']}", result.stdout)

    def test_refuses_marker_in_remote_branch_name(self) -> None:
        base = self.git("rev-parse", "HEAD")
        sha = self.commit_file("a.txt", "clean\n", "clean")
        branch = f"refs/heads/{self.content}"

        result = self.push(base, sha, branch=branch)

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"push ref {branch}: ", result.stdout)

    def test_passes_clean_range_and_ignores_history_already_pushed(self) -> None:
        self.commit_file("old.txt", f"{self.content}\n", "already public")
        base = self.git("rev-parse", "HEAD")
        sha = self.commit_file("a.txt", "clean\n", "clean")

        result = self.push(base, sha)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_without_from_ref_scans_all_history_being_published(self) -> None:
        first = self.commit_file("old.txt", f"{self.content}\n", "first")
        sha = self.commit_file("old.txt", "clean\n", "scrubbed")

        result = self.push(None, sha)

        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{first[:12]} old.txt:1: ", result.stdout)

    def test_outside_git_pre_push_is_an_error_not_a_pass(self) -> None:
        result = self.run_in_repo("push")

        self.assertEqual(result.returncode, 2)
        self.assertIn("remote", result.stderr)

    def test_unreadable_update_is_an_error_not_a_pass(self) -> None:
        result = self.push_updates("refs/heads/main deadbeef")

        self.assertEqual(result.returncode, 2)
        self.assertIn("unreadable pre-push update", result.stderr)


class AuditTest(GitRepoTest):
    def test_tree_lists_every_current_hit_by_path_and_line(self) -> None:
        self.write("a.txt", f"clean\n{self.content}\nclean\n{self.content}\n")
        self.write(self.path, "clean\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "hits")

        result = self.run_in_repo("tree")

        self.assertEqual(result.returncode, 1)
        self.assertIn("a.txt:2: ", result.stdout)
        self.assertIn("a.txt:4: ", result.stdout)
        self.assertIn(f"{self.path}: {self.first('path')['id']} (path)", result.stdout)
        self.assertNotIn("README.md", result.stdout)

    def test_tree_scans_binary_files(self) -> None:
        self.write("blob.bin", f"\x00{self.content}")
        self.git("add", "blob.bin")
        self.git("commit", "-q", "-m", "binary")

        result = self.run_in_repo("tree")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("blob.bin:1: ", result.stdout)

    def test_history_lists_hits_that_no_longer_exist_in_the_tree(self) -> None:
        self.git("checkout", "-q", "-b", "side")
        sha = self.commit_file("gone.txt", f"{self.content}\n", "add")
        self.git("rm", "-q", "gone.txt")
        self.git("commit", "-q", "-m", "remove")
        self.git("checkout", "-q", "main")

        tree = self.run_in_repo("tree")
        history = self.run_in_repo("history")
        main_only = self.run_in_repo("history", "--", "main")

        self.assertEqual(tree.returncode, 0, tree.stdout + tree.stderr)
        self.assertEqual(history.returncode, 1)
        self.assertIn(f"{sha[:12]} gone.txt:1: ", history.stdout)
        self.assertEqual(main_only.returncode, 0, main_only.stdout + main_only.stderr)


class InstallTest(GitRepoTest):
    def test_check_install_refuses_until_install_registers_the_push_hook(self) -> None:
        before = self.run_in_repo("check-install")
        installed = self.run_in_repo("install")
        after = self.run_in_repo("check-install")
        self.git("config", "hook.marker-gate.enabled", "false")
        disabled = self.run_in_repo("check-install")
        reinstalled = self.run_in_repo("install")

        self.assertEqual(before.returncode, 2)
        self.assertIn("bin/marker-gate install", before.stderr)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(self.git("hook", "list", "pre-push"), "marker-gate")
        self.assertEqual(self.git("config", "--get-all", "hook.marker-gate.event"), "pre-push")
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(disabled.returncode, 2)
        self.assertEqual(reinstalled.returncode, 0, reinstalled.stderr)


@dataclass(frozen=True)
class Delivery:
    """A change reaching the gate. Every mode must report `hit` (a location such
    as `notes.md:2`), except that a plain `git diff`, the input an auditor
    would pipe to `diff`, may leave the content out: then `unchecked_at` names
    the file the diff mode must refuse as unchecked."""

    name: str
    change: Callable[["DeliveryTableTest"], None]
    hit: Callable[["DeliveryTableTest"], str]
    before: Callable[["DeliveryTableTest"], None] = lambda test: None
    unchecked_at: Callable[["DeliveryTableTest"], str] | None = None


def new_file(path: str, *parts: bytes | None) -> Callable[["DeliveryTableTest"], None]:
    """Stage `path` holding `parts`, with None standing for the content marker."""
    return lambda test: test.stage(
        path, b"".join(test.marker if part is None else part for part in parts)
    )


def allowed_file(*lines: bytes | None) -> Callable[["DeliveryTableTest"], None]:
    """Commit the allowlisted docs/allowed.md, its marker exempt only at that path."""
    return lambda test: test.commit_file(
        "docs/allowed.md",
        b"".join((test.marker if line is None else line) + b"\n" for line in lines),
        "allowed",
    )


def at(location: str) -> Callable[["DeliveryTableTest"], str]:
    return lambda test: location


SEPARATORS = {
    "cr": b"\r",
    "vt": b"\x0b",
    "ff": b"\x0c",
    "fs": b"\x1c",
    "gs": b"\x1d",
    "rs": b"\x1e",
    "nel": "\u0085".encode(),
    "line-separator": "\u2028".encode(),
    "paragraph-separator": "\u2029".encode(),
}
ALLOWED_LINES = (None, b"line two", b"line three", b"line four")


def rename_allowed(test: "DeliveryTableTest", changed: bool) -> None:
    (test.repo / "notes").mkdir()
    test.git("mv", "docs/allowed.md", "notes/moved.md")
    if changed:
        test.stage(
            "notes/moved.md", (test.repo / "notes/moved.md").read_bytes().replace(b"four", b"4")
        )


def copy_allowed(test: "DeliveryTableTest", changed: bool) -> None:
    original = (test.repo / "docs/allowed.md").read_bytes()
    test.stage("notes/copy.md", original + (b"line five\n" if changed else b""))
    test.stage("docs/allowed.md", original + b"line five\n")


def conflicting_merge(test: "DeliveryTableTest") -> None:
    test.git("checkout", "-q", "-b", "side")
    test.commit_file("README.md", "side\n", "side")
    test.git("checkout", "-q", "main")
    test.commit_file("README.md", "main\n", "main")


def resolve_merge_with_marker(test: "DeliveryTableTest") -> None:
    test.git("merge", "-q", "side", check=False)
    test.stage("README.md", test.marker + b"\n")


def gitlink(test: "DeliveryTableTest") -> None:
    test.git(
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{test.git('rev-parse', 'HEAD')},{test.path}",
    )


def symlink_to_marker(test: "DeliveryTableTest") -> None:
    (test.repo / "link").symlink_to(f"../{test.content}")
    test.git("add", "link")


def chmod_marker_path(test: "DeliveryTableTest") -> None:
    (test.repo / test.path).chmod(0o755)
    test.git("add", "--", test.path)


QUOTED_SUFFIX = '-"q"\t\\-é'

DELIVERIES = (
    Delivery("lf-lines", new_file("notes.md", b"clean\n", None, b"\n"), at("notes.md:2")),
    Delivery("crlf-lines", new_file("notes.md", b"clean\r\n", None, b"\r\n"), at("notes.md:2")),
    *(
        Delivery(
            f"{name}-inside-line",
            new_file("notes.md", b"clean" + separator, None, b"\n"),
            at("notes.md:1"),
        )
        for name, separator in SEPARATORS.items()
    ),
    Delivery(
        "nul-inside-line",
        new_file("notes.md", b"clean\x00", None, b"\n"),
        at("notes.md:1"),
        unchecked_at=at("notes.md"),
    ),
    Delivery(
        "binary-file",
        new_file(
            "assets/logo.png", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00", None, b"\x00\xff\n"
        ),
        at("assets/logo.png:3"),
        unchecked_at=at("assets/logo.png"),
    ),
    Delivery(
        "binary-attribute",
        new_file("data/notes.dat", b"clean ", None, b"\n"),
        at("data/notes.dat:1"),
        before=lambda test: test.commit_file(".gitattributes", "*.dat binary\n", "attributes"),
        unchecked_at=at("data/notes.dat"),
    ),
    Delivery(
        "utf-16-file",
        lambda test: test.stage("notes.txt", f"clean {test.content}\n".encode("utf-16")),
        at("notes.txt:1"),
        unchecked_at=at("notes.txt"),
    ),
    Delivery("no-final-newline", new_file("notes.md", b"clean\n", None), at("notes.md:2")),
    Delivery("symlink-target", symlink_to_marker, at("link:1")),
    Delivery(
        "new-file-path", lambda test: test.stage(test.path, b"clean\n"), lambda test: test.path
    ),
    Delivery(
        "mode-only-change",
        chmod_marker_path,
        lambda test: test.path,
        before=lambda test: test.commit_file(test.path, "clean\n", "path"),
    ),
    Delivery(
        "quoted-path",
        lambda test: test.stage(test.path + QUOTED_SUFFIX, b"clean\n"),
        lambda test: test.path + QUOTED_SUFFIX,
    ),
    Delivery(
        "submodule-path",
        gitlink,
        lambda test: test.path,
        before=lambda test: test.git("config", "diff.submodule", "log"),
        unchecked_at=lambda test: test.path,
    ),
    Delivery(
        "rename-unchanged",
        lambda test: rename_allowed(test, changed=False),
        at("notes/moved.md:1"),
        before=allowed_file(*ALLOWED_LINES),
        unchecked_at=at("notes/moved.md"),
    ),
    Delivery(
        "rename-with-change",
        lambda test: rename_allowed(test, changed=True),
        at("notes/moved.md:1"),
        before=allowed_file(*ALLOWED_LINES),
        unchecked_at=at("notes/moved.md"),
    ),
    Delivery(
        "copy-unchanged",
        lambda test: copy_allowed(test, changed=False),
        at("notes/copy.md:1"),
        before=lambda test: (
            allowed_file(*ALLOWED_LINES)(test),
            test.git("config", "diff.renames", "copies"),
        ),
        unchecked_at=at("notes/copy.md"),
    ),
    Delivery(
        "copy-with-change",
        lambda test: copy_allowed(test, changed=True),
        at("notes/copy.md:1"),
        before=lambda test: (
            allowed_file(*ALLOWED_LINES)(test),
            test.git("config", "diff.renames", "copies"),
        ),
        unchecked_at=at("notes/copy.md"),
    ),
    Delivery(
        "merge-resolution", resolve_merge_with_marker, at("README.md:1"), before=conflicting_merge
    ),
)


class DeliveryTableTest(GitRepoTest):
    """Each row through every mode: staged, diff of a plain `git diff --cached`,
    push of the commit, history of the commit, and tree of the result."""

    def setUp(self) -> None:
        super().setUp()
        self.marker = self.content.encode()
        content_id = self.first("content")["id"]
        self.allowed = dump_patterns(
            self.scratch / "allowed.toml",
            self.patterns,
            [
                {
                    "path": "docs/allowed.md",
                    "pattern": content_id,
                    "reason": "fixture for moved content",
                }
            ],
        )

    def stage(self, path: str, data: bytes) -> None:
        self.write(path, data)
        self.git("add", "--", path)

    def test_every_delivery_is_scanned_in_every_mode(self) -> None:
        names = [row.name for row in DELIVERIES]
        self.assertEqual(len(names), len(set(names)))
        for row in DELIVERIES:
            self.fresh_repo(row.name)
            row.before(self)
            base = self.git("rev-parse", "HEAD")
            row.change(self)
            staged = self.run_in_repo("staged", patterns=self.allowed)
            plain_diff = subprocess.run(
                ["git", "diff", "--cached", "--no-color"],
                cwd=self.repo,
                env=GIT_ENV,
                capture_output=True,
                check=True,
            ).stdout
            diff = self.run_in_repo("diff", "-", patterns=self.allowed, stdin=plain_diff)
            self.git("commit", "-q", "-m", "change")
            head = self.git("rev-parse", "HEAD")
            results = {
                "staged": (staged, ""),
                "push": (
                    self.push_updates(
                        f"refs/heads/main {head} refs/heads/main {base}", patterns=self.allowed
                    ),
                    f"{head[:12]} ",
                ),
                "history": (
                    self.run_in_repo("history", "--", f"{base}..{head}", patterns=self.allowed),
                    f"{head[:12]} ",
                ),
                "tree": (self.run_in_repo("tree", patterns=self.allowed), ""),
            }
            hit = row.hit(self)
            for mode, (result, prefix) in results.items():
                with self.subTest(row=row.name, mode=mode):
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(f"\n{prefix}{hit}: ", "\n" + result.stdout)
            with self.subTest(row=row.name, mode="diff"):
                self.assertEqual(diff.returncode, 1, diff.stdout + diff.stderr)
                if row.unchecked_at:
                    self.assertIn(f"\n{row.unchecked_at(self)}", "\n" + diff.stdout)
                    self.assertIn(f": {UNCHECKED}: ", diff.stdout)
                else:
                    self.assertIn(f"\n{hit}: ", "\n" + diff.stdout)


@dataclass(frozen=True)
class Push:
    """A push: `scenario` builds commits and returns the remote argument, the
    pre-push updates git would send, and the expected hit (None: clean)."""

    name: str
    scenario: Callable[["PushTableTest"], tuple[str, list[str], str | None]]


def update(local: str, ref: str, remote_oid: str = ZERO_OID, remote_ref: str | None = None) -> str:
    return f"{ref} {local} {remote_ref or ref} {remote_oid}"


def marker_commit(test: "PushTableTest", path: str = "notes.md") -> str:
    return test.commit_file(path, f"{test.content}\n", "add notes")


def second_ref_new_branch(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    base = test.git("rev-parse", "HEAD")
    clean = test.commit_file("a.txt", "clean\n", "clean")
    test.git("checkout", "-q", "-b", "side", base)
    marked = marker_commit(test)
    return (
        "origin",
        [update(clean, "refs/heads/main", base), update(marked, "refs/heads/side")],
        f"{marked[:12]} notes.md:1",
    )


def first_ref_new_branch(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    remote, updates, hit = second_ref_new_branch(test)
    return remote, updates[::-1], hit


def delete_then_update(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    base = test.git("rev-parse", "HEAD")
    marked = marker_commit(test)
    deletion = f"(delete) {ZERO_OID} refs/heads/old {base}"
    return (
        "origin",
        [deletion, update(marked, "refs/heads/main", base)],
        f"{marked[:12]} notes.md:1",
    )


def force_push(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    base = test.git("rev-parse", "HEAD")
    replaced = test.commit_file("a.txt", "replaced\n", "replaced")
    test.git("reset", "-q", "--hard", base)
    marked = marker_commit(test)
    return "origin", [update(marked, "refs/heads/main", replaced)], f"{marked[:12]} notes.md:1"


def remote_oid_unknown_here(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    marked = marker_commit(test)
    return "origin", [update(marked, "refs/heads/main", "1" * 40)], f"{marked[:12]} notes.md:1"


def push_to_url(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    marked = marker_commit(test)
    return "../remote.git", [update(marked, "refs/heads/main")], f"{marked[:12]} notes.md:1"


def new_branch_on_public_history(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    marker_commit(test, "old.md")
    test.git("update-ref", "refs/remotes/origin/main", "HEAD")
    test.git("checkout", "-q", "-b", "side")
    clean = test.commit_file("a.txt", "clean\n", "clean")
    return "origin", [update(clean, "refs/heads/side")], None


def annotated_tag_message(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    test.git("update-ref", "refs/remotes/origin/main", "HEAD")
    test.git("tag", "-a", "v1", "-m", f"release {test.content}")
    tag = test.git("rev-parse", "refs/tags/v1")
    return "origin", [update(tag, "refs/tags/v1")], f"{tag[:12]} tag:6"


def tag_of_a_tag(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    test.git("update-ref", "refs/remotes/origin/main", "HEAD")
    test.git("tag", "-a", "v1", "-m", f"release {test.content}")
    test.git("tag", "-a", "v2", "-m", "clean", "v1")
    inner = test.git("rev-parse", "refs/tags/v1")
    return (
        "origin",
        [update(test.git("rev-parse", "refs/tags/v2"), "refs/tags/v2")],
        f"{inner[:12]} tag:6",
    )


def tag_name(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    test.git("update-ref", "refs/remotes/origin/main", "HEAD")
    head = test.git("rev-parse", "HEAD")
    return (
        "origin",
        [update(head, f"refs/tags/{test.content}")],
        f"push ref refs/tags/{test.content}",
    )


def second_ref_name(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    base = test.git("rev-parse", "HEAD")
    clean = test.commit_file("a.txt", "clean\n", "clean")
    branch = f"refs/heads/{test.content}"
    updates = [
        update(clean, "refs/heads/main", base),
        update(clean, "refs/heads/side", remote_ref=branch),
    ]
    return "origin", updates, f"push ref {branch}"


def identity(role: str) -> Callable[["PushTableTest"], tuple[str, list[str], str | None]]:
    def scenario(test: "PushTableTest") -> tuple[str, list[str], str | None]:
        base = test.git("rev-parse", "HEAD")
        test.write("a.txt", "clean\n")
        test.git("add", "a.txt")
        variable = "GIT_AUTHOR_NAME" if role == "author" else "GIT_COMMITTER_NAME"
        test.git("commit", "-q", "-m", "clean", env={**GIT_ENV, variable: f"Bot {test.content}"})
        head = test.git("rev-parse", "HEAD")
        return "origin", [update(head, "refs/heads/main", base)], f"{head[:12]} {role}"

    return scenario


def only_deletes(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    marker_commit(test)
    return "origin", [f"(delete) {ZERO_OID} refs/heads/old {test.git('rev-parse', 'HEAD')}"], None


def clean_multi_ref(test: "PushTableTest") -> tuple[str, list[str], str | None]:
    base = test.git("rev-parse", "HEAD")
    clean = test.commit_file("a.txt", "clean\n", "clean")
    test.git("checkout", "-q", "-b", "side", base)
    other = test.commit_file("b.txt", "clean\n", "clean")
    return (
        "origin",
        [update(clean, "refs/heads/main", base), update(other, "refs/heads/side")],
        None,
    )


PUSHES = (
    Push("second-ref-new-branch", second_ref_new_branch),
    Push("first-ref-new-branch", first_ref_new_branch),
    Push("delete-then-update", delete_then_update),
    Push("force-push", force_push),
    Push("remote-oid-unknown-here", remote_oid_unknown_here),
    Push("push-to-url", push_to_url),
    Push("new-branch-on-public-history", new_branch_on_public_history),
    Push("annotated-tag-message", annotated_tag_message),
    Push("tag-of-a-tag", tag_of_a_tag),
    Push("tag-name", tag_name),
    Push("second-ref-name", second_ref_name),
    Push("author-identity", identity("author")),
    Push("committer-identity", identity("committer")),
    Push("only-deletes", only_deletes),
    Push("clean-multi-ref", clean_multi_ref),
)


class PushTableTest(GitRepoTest):
    def test_every_ref_update_is_scanned(self) -> None:
        names = [row.name for row in PUSHES]
        self.assertEqual(len(names), len(set(names)))
        for row in PUSHES:
            with self.subTest(row=row.name):
                self.fresh_repo(row.name)
                remote, updates, hit = row.scenario(self)
                result = self.push_updates(*updates, remote=remote)
                if hit is None:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                else:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(f"\n{hit}: ", "\n" + result.stdout)


class PrekPushTest(GitRepoTest):
    """Real pushes into a local bare repository, through this repository's own
    prek.toml and hook wiring, with the patterns under test as the default file.
    Commits are made before the hooks are installed, as commits made in another
    clone or by a rebase reach a push without passing the commit hook."""

    def setUp(self) -> None:
        super().setUp()
        self.prek = shutil.which("prek")
        self.assertIsNotNone(self.prek, "prek (pinned in mise.toml) must be on PATH")
        config = self.scratch / "config"
        (config / "marker-gate").mkdir(parents=True)
        dump_patterns(
            config / "marker-gate" / "patterns.toml",
            self.patterns,
            [
                {
                    "path": "bin/marker-gate",
                    "pattern": pattern["id"],
                    "reason": "the gate's own format example",
                }
                for pattern in self.patterns
                if scans(pattern, "content")
            ],
        )
        self.env = {**GIT_ENV, "XDG_CONFIG_HOME": str(config)}
        self.remote = self.scratch / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], env=GIT_ENV, check=True)
        self.git("remote", "add", "origin", str(self.remote))
        (self.repo / "bin").mkdir()
        shutil.copy2(SCRIPT, self.repo / "bin" / "marker-gate")
        shutil.copyfile(ROOT / "prek.toml", self.repo / "prek.toml")
        self.git("add", "bin", "prek.toml")
        self.git("commit", "-q", "-m", "hooks")

    def install_hooks(self, gate: bool = True) -> None:
        subprocess.run(
            [str(self.prek), "install"],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            check=True,
        )
        if gate:
            self.run_in_repo("install", env=self.env).check_returncode()

    def branch_off_main(self, path: str, text: str) -> str:
        self.git("checkout", "-q", "-b", "side", "main~1")
        sha = self.commit_file(path, text, "side")
        self.git("checkout", "-q", "main")
        return sha

    def real_push(self, *refs: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "push", "origin", *refs],
            cwd=self.repo,
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

    def remote_refs(self) -> str:
        return subprocess.run(
            [
                "git",
                "--git-dir",
                str(self.remote),
                "for-each-ref",
                "--format=%(refname) %(objectname)",
            ],
            env=GIT_ENV,
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    def test_push_is_refused_until_the_gate_is_installed(self) -> None:
        self.install_hooks(gate=False)
        refused = self.real_push("main")
        self.run_in_repo("install", env=self.env).check_returncode()
        accepted = self.real_push("main")

        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("bin/marker-gate install", refused.stdout + refused.stderr)
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)

    def test_multi_ref_push_refuses_marker_in_second_ref(self) -> None:
        self.commit_file("a.txt", "clean\n", "clean")
        marked = self.branch_off_main("notes.md", f"{self.content}\n")
        self.install_hooks()

        result = self.real_push("main", "side")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{marked[:12]} notes.md:1: ", result.stdout + result.stderr)
        self.assertEqual(self.remote_refs(), "")

    def test_clean_multi_ref_push_lands(self) -> None:
        main = self.commit_file("a.txt", "clean\n", "clean")
        side = self.branch_off_main("b.txt", "clean\n")
        self.install_hooks()

        result = self.real_push("main", "side")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.remote_refs(), f"refs/heads/main {main}\nrefs/heads/side {side}\n")

    def test_commit_through_a_temporary_index_is_refused(self) -> None:
        self.install_hooks()
        self.write("README.md", f"{self.content}\n")
        for args in (["-a"], ["--only", "README.md"]):
            with self.subTest(args=args):
                result = subprocess.run(
                    ["git", "-c", "commit.gpgsign=false", "commit", "-m", "notes", *args],
                    cwd=self.repo,
                    env=self.env,
                    text=True,
                    capture_output=True,
                    check=False,
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("README.md:1: ", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
