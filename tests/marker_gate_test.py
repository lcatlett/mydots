"""Tests for bin/marker-gate.

Fixtures in tests/fixtures/marker-gate are unified diffs holding a neutral
{{marker}} placeholder; each test substitutes the sample of every pattern in the
patterns file under test, so no private marker is ever stored in this repository.
Expectation comes from the fixture name:

    deny-content-*   refused for every pattern that scans content
    deny-path-*      refused for every pattern that scans paths
    allow-*          passes silently for every pattern

A deny fixture's first line, `# expect: <location>`, is where the hit must be
reported. The handler is executed directly, as prek does, so its shebang and
executable bit are under test too.

Patterns under test default to the neutral fixture file; point
MARKER_GATE_TEST_PATTERNS at the private file to prove the real list.
"""

import json
import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "marker-gate"
FIXTURES = ROOT / "tests" / "fixtures" / "marker-gate"
PATTERNS = Path(os.environ.get("MARKER_GATE_TEST_PATTERNS", FIXTURES / "patterns.toml"))
PLACEHOLDER = "{{marker}}"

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
        stdin: str | None = None,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), "--patterns", str(patterns), *args],
            input=stdin,
            cwd=cwd or self.scratch,
            env=env or GIT_ENV,
            text=True,
            capture_output=True,
            check=False,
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
            if name.startswith("allow-"):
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
                        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                        self.assertIn(f"{location}: {pattern['id']}", result.stdout)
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
        self.repo = self.scratch / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commit_file("README.md", "clean\n", "initial")
        self.content = self.first("content")["sample"]
        self.path = self.first("path")["sample"]

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", *args],
            cwd=self.repo,
            env=GIT_ENV,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()

    def write(self, path: str, text: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit_file(self, path: str, text: str, message: str) -> str:
        self.write(path, text)
        self.git("add", "--", path)
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def run_in_repo(self, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return self.gate(*args, cwd=self.repo, **kwargs)

    def push(self, from_ref: str | None, to_ref: str, branch: str = "refs/heads/main"):
        env = {**GIT_ENV, "PRE_COMMIT_TO_REF": to_ref, "PRE_COMMIT_REMOTE_BRANCH": branch}
        if from_ref:
            env["PRE_COMMIT_FROM_REF"] = from_ref
        return self.run_in_repo("push", env=env)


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

    def test_outside_prek_pre_push_is_an_error_not_a_pass(self) -> None:
        result = self.run_in_repo("push")

        self.assertEqual(result.returncode, 2)
        self.assertIn("PRE_COMMIT_TO_REF", result.stderr)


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

    def test_tree_skips_binary_files(self) -> None:
        self.write("blob.bin", f"\x00{self.content}")
        self.git("add", "blob.bin")
        self.git("commit", "-q", "-m", "binary")

        result = self.run_in_repo("tree")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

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


if __name__ == "__main__":
    unittest.main()
