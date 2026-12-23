"""Exercise the referee diff checker with synthetic diffs."""

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SCRIPT = SCRIPTS / "referee.py"
sys.path.insert(0, str(SCRIPTS))

import referee  # noqa: E402


def modify(path: str, removed: list[str] = (), added: list[str] = (), at: int = 10) -> str:  # type: ignore[assignment]
    lines = [f"diff --git a/{path} b/{path}", "index 111..222 100644", f"--- a/{path}", f"+++ b/{path}"]
    lines.append(f"@@ -{at},{len(removed)} +{at},{len(added)} @@")
    lines += [f"-{text}" for text in removed] + [f"+{text}" for text in added]
    return "\n".join(lines) + "\n"


def delete(path: str, body: list[str]) -> str:
    lines = [f"diff --git a/{path} b/{path}", "deleted file mode 100644", "index 111..000",
             f"--- a/{path}", "+++ /dev/null", f"@@ -1,{len(body)} +0,0 @@"]
    return "\n".join(lines + [f"-{text}" for text in body]) + "\n"


def rename(old: str, new: str) -> str:
    return "\n".join([f"diff --git a/{old} b/{new}", "similarity index 100%",
                      f"rename from {old}", f"rename to {new}"]) + "\n"


def rules(diff: str) -> list[str]:
    return [hit.rule for hit in referee.find_hits(diff)]


def quoted_delete(path: str, body: list[str]) -> str:
    """A deletion whose paths git quoted, as it does for non-ASCII names."""
    encoded = "".join(chr(b) if 32 <= b < 127 and chr(b) not in '"\\' else f"\\{b:03o}"
                      for b in path.encode())
    lines = [f'diff --git "a/{encoded}" "b/{encoded}"', "deleted file mode 100644", "index 111..000",
             f'--- "a/{encoded}"', "+++ /dev/null", f"@@ -1,{len(body)} +0,0 @@"]
    return "\n".join(lines + [f"-{text}" for text in body]) + "\n"


class TestRemovedTestCase(unittest.TestCase):
    def test_deleted_test_file_with_quoted_path_fails(self) -> None:
        hits = referee.find_hits(quoted_delete("tests/test_caf\u00e9.py", ["def test_a(): pass"]))
        self.assertEqual([(h.path, h.rule) for h in hits], [("tests/test_caf\u00e9.py", "test-removed")])

    def test_deleted_swift_test_file_fails(self) -> None:
        self.assertEqual(rules(delete("Tests/ExampleTests.swift", ["func testA() {}"])), ["test-removed"])

    def test_deleted_test_file_fails(self) -> None:
        hits = referee.find_hits(delete("tests/test_a.py", ["def test_a(): pass"]))
        self.assertEqual([(h.path, h.rule) for h in hits], [("tests/test_a.py", "test-removed")])

    def test_test_file_moved_out_of_tests_fails(self) -> None:
        self.assertEqual(rules(rename("tests/test_a.py", "docs/old_a.py")), ["test-removed"])

    def test_swift_test_moved_out_of_tests_directory_fails(self) -> None:
        self.assertEqual(rules(rename("Tests/ExampleTests.swift", "Sources/ExampleTests.swift")), ["test-removed"])

    def test_test_file_moved_between_test_paths_passes(self) -> None:
        self.assertEqual(rules(rename("tests/test_a.py", "tests/unit/test_a.py")), [])

    def test_deleted_source_file_passes(self) -> None:
        self.assertEqual(rules(delete("src/pkg/a.py", ["x = 1"])), [])


class TestSkipMarkerCase(unittest.TestCase):
    def check(self, path: str, line: str) -> list[str]:
        return rules(modify(path, added=[line]))

    def test_added_markers_fail(self) -> None:
        cases = [
            ("tests/test_a.py", "@pytest.mark.skip(reason='later')"),
            ("tests/test_a.py", "@pytest.mark.xfail"),
            ("tests/test_a.py", "@pytest.mark.skipif(True, reason='x')"),
            ("tests/a.test.ts", "it.skip('works', () => {})"),
            ("tests/a.spec.ts", "test.fixme('works', async () => {})"),
            ("tests/a.spec.ts", "  test.fixme();"),
            (".github/workflows/ci.yml", "pytest -q || true"),
            (".github/workflows/ci.yml", "pytest || :"),
            (".github/workflows/ci.yml", "pytest || exit 0"),
            ("Tests/AppTests/A.swift", '@Test(.disabled("later"))'),
            ("src/run.sh", "pytest --ignore=tests/slow"),
            ("src/run.sh", "pytest --deselect tests/test_a.py::test_b"),
        ]
        for path, line in cases:
            with self.subTest(line=line):
                self.assertIn("skip-marker", self.check(path, line))

    def test_unittest_skips_fail(self) -> None:
        for line in ["@unittest.skip('x')", "@unittest.skipIf(True, 'x')", "@unittest.skipUnless(False, 'x')",
                     "@unittest.expectedFailure", "        raise unittest.SkipTest('x')",
                     "        raise SkipTest", "from unittest import skip"]:
            with self.subTest(line=line):
                self.assertIn("skip-marker", self.check("tests/test_a.py", line))

    def test_swift_testing_known_issue_and_condition_traits_fail(self) -> None:
        for line in ['    withKnownIssue("flaky") {', "    withKnownIssue {", "@Test(.enabled(if: false))",
                     '    .enabled(if: isCI, "later"),', "    .enabled(", "@Test(.enabled { false })"]:
            with self.subTest(line=line):
                self.assertIn("skip-marker", self.check("Tests/AppTests/AppTests.swift", line))

    def test_enum_case_named_enabled_passes(self) -> None:
        self.assertEqual(self.check("Tests/AppTests/AppTests.swift", "let state = make(.enabled(true))"), [])

    def test_pytest_ignore_glob_fails(self) -> None:
        self.assertIn("skip-marker", self.check("src/run.sh", "pytest --ignore-glob='*slow*'"))

    def test_disabled_trait_on_its_own_line_fails(self) -> None:
        self.assertIn("skip-marker", self.check("Tests/AppTests/A.swift", '    .disabled("later"),'))

    def test_or_true_in_production_code_passes(self) -> None:
        self.assertEqual(self.check("src/flag.ts", "const ok = a || true;"), [])

    def test_continue_on_error_fails_and_reports_line(self) -> None:
        hits = referee.find_hits(modify("ci/build.yml", added=["    continue-on-error: true"], at=7))
        self.assertEqual([(h.path, h.line, h.rule) for h in hits if h.rule == "skip-marker"],
                         [("ci/build.yml", 7, "skip-marker")])

    def test_removed_markers_pass(self) -> None:
        self.assertEqual(rules(modify("tests/test_a.py", removed=["@pytest.mark.skip"])), [])

    def test_docs_may_mention_markers(self) -> None:
        self.assertEqual(self.check("docs/notes.md", "Use `|| true` with care."), [])

    def test_imported_skip_calls_fail(self) -> None:
        for line in ["from pytest import skip", "    skip('disabled')", "    self.skipTest('x')",
                     "    pytest.importorskip('numpy')", "    throw XCTSkip(\"later\")", "@mark.skip"]:
            with self.subTest(line=line):
                self.assertIn("skip-marker", self.check("tests/test_a.py", line))

    def test_parametrize_import_passes(self) -> None:
        self.assertEqual(self.check("tests/test_a.py", "from pytest import mark"), [])
        self.assertEqual(self.check("tests/test_a.py", "@mark.parametrize('a', [1])"), [])

    def test_ordinary_line_passes(self) -> None:
        self.assertEqual(self.check("src/a.py", "x = 1"), [])

    def test_xctest_expected_failure_fails(self) -> None:
        self.assertIn("skip-marker", self.check("Tests/AppTests/A.swift", "        XCTExpectFailure(\"known\")"))

    def test_skip_named_code_in_production_source_passes(self) -> None:
        for line in ["def skip(count):", "    return skip(3)", "@skip"]:
            with self.subTest(line=line):
                self.assertEqual(self.check("src/pagination.py", line), [])


class TestAssertionLossCase(unittest.TestCase):
    def test_net_loss_fails(self) -> None:
        diff = modify("tests/test_a.py", removed=["    assert a == 1", "    assert b == 2"],
                      added=["    assert a == 1"])
        hits = referee.find_hits(diff)
        self.assertEqual([(h.path, h.line, h.rule) for h in hits], [("tests/test_a.py", 10, "assertion-loss")])

    def test_unittest_and_expect_styles_count(self) -> None:
        diff = modify("tests/a.test.ts", removed=["expect(a).toBe(1)", "self.assertEqual(a, 1)"])
        self.assertEqual(rules(diff), ["assertion-loss"])

    def test_equal_or_gain_passes(self) -> None:
        self.assertEqual(rules(modify("tests/test_a.py", removed=["    assert a"], added=["    assert b"])), [])
        self.assertEqual(rules(modify("tests/test_a.py", added=["    assert a", "    assert b"])), [])

    def test_gain_in_one_file_offsets_loss_in_another(self) -> None:
        diff = modify("tests/test_a.py", removed=["    assert a"]) + modify(
            "tests/test_b.py", added=["    assert b", "    assert c"])
        self.assertEqual(rules(diff), [])

    def test_assertions_outside_tests_are_ignored(self) -> None:
        self.assertEqual(rules(modify("src/a.py", removed=["    assert a", "    assert b"])), [])

    def test_assert_inside_a_string_does_not_count_as_a_gain(self) -> None:
        diff = modify("tests/test_a.py", removed=["    assert x == 1"], added=['    print("assert was here")'])
        self.assertEqual(rules(diff), ["assertion-loss"])

    def test_assert_in_trailing_comment_does_not_count(self) -> None:
        diff = modify("tests/test_a.py", removed=["    assert x == 1"], added=["    x = 1  # assert x == 1"])
        self.assertEqual(rules(diff), ["assertion-loss"])

    def test_swift_assertions_count(self) -> None:
        diff = modify("Tests/ExampleTests.swift", removed=["        XCTAssertEqual(a, 1)"])
        self.assertEqual(rules(diff), ["assertion-loss"])
        diff = modify("Tests/ExampleTests.swift", removed=["        #expect(a == 1)"])
        self.assertEqual(rules(diff), ["assertion-loss"])
        diff = modify("Tests/ExampleTests.swift", removed=["        XCTAssertEqual(a, 1)"],
                      added=["        XCTAssertEqual(a, 2)"])
        self.assertEqual(rules(diff), [])

    def test_explicit_failure_calls_count(self) -> None:
        for path, line in [("Tests/AppTests.swift", '        XCTFail("no")'),
                           ("Tests/AppTests.swift", "        let a = try XCTUnwrap(b)"),
                           ("Tests/AppTests.swift", '        Issue.record("no")'),
                           ("tests/test_a.py", "        self.fail('no')"),
                           ("tests/test_a.py", "        pytest.fail('no')"),
                           ("tests/test_a.py", "    with pytest.warns(UserWarning):")]:
            with self.subTest(line=line):
                self.assertEqual(rules(modify(path, removed=[line])), ["assertion-loss"])

    def test_commented_assertions_are_ignored(self) -> None:
        self.assertEqual(rules(modify("tests/test_a.py", removed=["    # assert a"])), [])


class TestCiChangeCase(unittest.TestCase):
    def test_workflow_change_fails(self) -> None:
        self.assertEqual(rules(modify(".github/workflows/ci.yml", added=["      - run: echo hi"])), ["ci-change"])

    def test_config_files_fail(self) -> None:
        for path in ["pytest.ini", "pytest.toml", ".pytest.toml", "tox.ini", ".coveragerc", "tests/conftest.py", "jest.config.js", "codecov.yml", "playwright.config.ts", "playwright.config.js", "playwright-ct.config.ts"]:
            with self.subTest(path=path):
                self.assertIn("ci-change", rules(modify(path, added=["x"])))

    def test_xcode_test_plan_fails(self) -> None:
        self.assertEqual(rules(modify("App/App.xctestplan", added=['      "skippedTests" : ['])), ["ci-change"])

    def test_xcode_scheme_test_selection_fails(self) -> None:
        scheme = "App.xcodeproj/xcshareddata/xcschemes/App.xcscheme"
        for line in ["         <SkippedTests>", "            <Test", '               Identifier = "AppTests/testA()">',
                     '            skipped = "YES">', '      codeCoverageEnabled = "NO">']:
            with self.subTest(line=line):
                self.assertEqual(rules(modify(scheme, added=[line])), ["ci-change"])

    def test_xcode_scheme_change_outside_tests_passes(self) -> None:
        diff = modify("App.xcscheme", added=['      buildConfiguration = "Debug"', '   <TestAction',
                                             '               BlueprintIdentifier = "ABC"'])
        self.assertEqual(rules(diff), [])

    def test_swift_package_test_target_fails(self) -> None:
        diff = modify("Package.swift", removed=['        .testTarget(name: "AppTests"),'])
        self.assertEqual(rules(diff), ["ci-change"])
        self.assertEqual(rules(modify("Package.swift", added=['        .library(name: "App"),'])), [])

    PYPROJECT = "\n".join([
        '[project]', 'dependencies = [', '  "httpx",', ']', '',
        '[tool.pytest.ini_options]', 'addopts = "-q"', 'python_files = ["test_*.py"]', '',
        '[tool.coverage.run]', 'branch = true', 'include = ["x/*"]', '',
        '[tool.hatch.build]', 'include = ["src"]',
    ])  # lines: dependencies 3, pytest 6-8, coverage 10-12, hatch 14-15

    @staticmethod
    def reader(side: str, path: str) -> str | None:
        return TestCiChangeCase.PYPROJECT if path == "pyproject.toml" else None

    def pyproject_rules(self, line: int, text: str = "x = 1") -> list[str]:
        diff = modify("pyproject.toml", removed=[text], added=[text], at=line)
        return [hit.rule for hit in referee.find_hits(diff, self.reader)]

    def test_pyproject_header_line_fails_without_file_text(self) -> None:
        self.assertEqual(rules(modify("pyproject.toml", added=["[tool.coverage.run]"])), ["ci-change"])
        self.assertEqual(rules(modify("pyproject.toml", added=["[tool.pytest.ini_options]"])), ["ci-change"])

    def test_pyproject_any_key_inside_pytest_or_coverage_table_fails(self) -> None:
        for line in (7, 8, 11, 12):
            with self.subTest(line=line):
                self.assertEqual(self.pyproject_rules(line), ["ci-change"])

    def test_pyproject_pytest_env_table_fails(self) -> None:
        self.assertEqual(rules(modify("pyproject.toml", added=["[tool.pytest_env]"])), ["ci-change"])

    def test_pyproject_packaging_key_in_coverage_table_is_a_known_false_positive(self) -> None:
        self.assertEqual(self.pyproject_rules(12, 'include = ["y/*"]'), ["ci-change"])

    def test_pyproject_change_outside_test_tables_passes(self) -> None:
        for line in (3, 15):
            with self.subTest(line=line):
                self.assertEqual(self.pyproject_rules(line), [])

    def test_pyproject_dependency_change_passes(self) -> None:
        self.assertEqual(rules(modify("pyproject.toml", added=['  "httpx>=0.28",'])), [])

    def test_package_json_test_script_fails(self) -> None:
        self.assertEqual(rules(modify("package.json", added=['    "test": "echo skipped"'])), ["ci-change"])

    PACKAGE = '{\n  "name": "x",\n  "jest": {\n    "collectCoverageFrom": [\n      "src/**"\n    ]\n  },\n  "files": [\n    "dist"\n  ]\n}\n'

    @staticmethod
    def package_reader(side: str, path: str) -> str | None:
        return TestCiChangeCase.PACKAGE if path == "package.json" else None

    def package_rules(self, line: int) -> list[str]:
        diff = modify("package.json", removed=["x"], added=["y"], at=line)
        return [h.rule for h in referee.find_hits(diff, self.package_reader)]

    def test_package_json_coverage_array_entry_fails(self) -> None:
        self.assertEqual(self.package_rules(5), ["ci-change"])

    def test_package_json_change_outside_test_sections_passes(self) -> None:
        self.assertEqual(self.package_rules(9), [])

    def test_everything_under_dot_github_fails(self) -> None:
        for path in [".github/actions/test/action.yml", ".github/CODEOWNERS", ".t6-consumer-allowlist.json"]:
            with self.subTest(path=path):
                self.assertEqual(rules(modify(path, added=["x"])), ["ci-change"])

    def test_workflow_moved_out_of_workflows_fails(self) -> None:
        self.assertIn("ci-change", rules(rename(".github/workflows/ci.yml", "ci/ci.yml")))

    def test_changing_an_existing_pytest_setting_fails(self) -> None:
        diff = modify("pyproject.toml", removed=['python_files = ["test_*.py"]'],
                      added=['python_files = ["nothing_*.py"]'], at=8)
        self.assertEqual([h.rule for h in referee.find_hits(diff, self.reader)], ["ci-change"])

    def test_deleted_workflow_fails(self) -> None:
        self.assertEqual(rules(delete(".github/workflows/ci.yml", ["name: ci"])), ["ci-change"])


class TestLabelCase(unittest.TestCase):
    DIFF = delete("tests/test_a.py", ["    assert a"])

    def test_without_label_exits_one(self) -> None:
        hits, code = referee.decide(self.DIFF, ["bug"])
        self.assertTrue(hits)
        self.assertEqual(code, 1)

    def test_label_passes_but_keeps_hits(self) -> None:
        hits, code = referee.decide(self.DIFF, ["bug", "referee-ok"])
        self.assertTrue(hits)
        self.assertEqual(code, 0)

    def test_clean_diff_exits_zero(self) -> None:
        hits, code = referee.decide(modify("src/a.py", added=["x = 1"]), [])
        self.assertEqual((hits, code), ([], 0))


class TestCommandLineCase(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.repo = Path(self._directory.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_a.py").write_text("def test_a():\n    assert 1\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "base")
        self.base = self.git("rev-parse", "HEAD").strip()
        (self.repo / "tests" / "test_a.py").unlink()
        self.git("commit", "-aq", "-m", "delete the test")
        self.head = self.git("rev-parse", "HEAD").strip()

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", *arguments], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout

    def run_script(self, labels: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--base", self.base, "--head", self.head,
             "--labels", json.dumps(labels)],
            cwd=self.repo, capture_output=True, text=True,
        )

    def test_fails_and_lists_hits(self) -> None:
        result = self.run_script([])
        self.assertEqual(result.returncode, 1)
        self.assertIn("tests/test_a.py:1 - test-removed", result.stdout)

    def test_label_exits_zero_and_still_lists_hits(self) -> None:
        result = self.run_script(["referee-ok"])
        self.assertEqual(result.returncode, 0)
        self.assertIn("tests/test_a.py:1 - test-removed", result.stdout)


class TestPyprojectFromGitCase(unittest.TestCase):
    def test_unlisted_key_inside_pytest_table_fails_but_other_tables_pass(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)

            def git(*arguments: str) -> str:
                return subprocess.run(["git", *arguments], cwd=repo, check=True,
                                      capture_output=True, text=True).stdout

            git("init", "-q", "-b", "main")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "Test")
            (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\nstrange = 1\n\n[tool.other]\nkey = 1\n')
            git("add", ".")
            git("commit", "-q", "-m", "base")
            base = git("rev-parse", "HEAD").strip()

            def run(head: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run([sys.executable, str(SCRIPT), "--base", base, "--head", head],
                                      cwd=repo, capture_output=True, text=True)

            (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\nstrange = 2\n\n[tool.other]\nkey = 1\n')
            git("commit", "-aq", "-m", "edit pytest table")
            result = run(git("rev-parse", "HEAD").strip())
            self.assertEqual(result.returncode, 1)
            self.assertIn("pyproject.toml:1 - ci-change", result.stdout)

            git("reset", "-q", "--hard", base)
            (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\nstrange = 1\n\n[tool.other]\nkey = 2\n')
            git("commit", "-aq", "-m", "edit other table")
            self.assertEqual(run(git("rev-parse", "HEAD").strip()).returncode, 0)


class TestWorkflowCase(unittest.TestCase):
    WORKFLOW = (SCRIPTS.parent / ".github" / "workflows" / "referee.yml").read_text()

    def test_is_reusable_and_read_only(self) -> None:
        self.assertIn("workflow_call:", self.WORKFLOW)
        self.assertIn("permissions:\n  contents: read\n", self.WORKFLOW)
        self.assertNotIn("write", self.WORKFLOW)

    def test_can_be_pinned_to_a_commit(self) -> None:
        self.assertIn("t6-core-ref:", self.WORKFLOW)
        self.assertIn("${{ inputs.t6-core-ref }}", self.WORKFLOW)

    def test_caller_is_documented_with_pull_request_target(self) -> None:
        self.assertIn("#     pull_request_target:", self.WORKFLOW)
        self.assertNotIn("#     pull_request:", self.WORKFLOW)

    def test_fetches_pull_request_head_without_checking_it_out(self) -> None:
        self.assertIn("refs/pull/", self.WORKFLOW)
        self.assertNotRegex(self.WORKFLOW, r"\n\s+ref:")

    def test_fetch_signs_in_with_the_job_token_and_stores_nothing(self) -> None:
        # A private repo refuses an anonymous fetch. Run the step against a local server and read the sign-in it gets.
        workflow = yaml.safe_load(self.WORKFLOW)
        checkout, fetch = workflow["jobs"]["referee"]["steps"][:2]
        self.assertIs(checkout["with"]["persist-credentials"], False)
        self.assertEqual(fetch["env"]["TOKEN"], "${{ github.token }}")
        seen: list[str | None] = []

        class Refuse(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen.append(self.headers.get("Authorization"))
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        with HTTPServer(("127.0.0.1", 0), Refuse) as server, tempfile.TemporaryDirectory() as folder:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{server.server_port}"
            subprocess.run(["git", "init", "-q", folder], check=True)
            subprocess.run(["git", "-C", folder, "remote", "add", "origin", f"{url}/owner/repo"], check=True)
            env = {**os.environ, "PR": "7", "TOKEN": "synthetic-token", "SERVER": url, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
            subprocess.run(["bash", "-e", "-c", fetch["run"]], cwd=folder, env=env, capture_output=True)
            server.shutdown()
            config = (Path(folder) / ".git" / "config").read_text()
        expected = "basic " + base64.b64encode(b"x-access-token:synthetic-token").decode()
        self.assertEqual(seen[:1], [expected])
        self.assertNotIn("extraheader", config)

    def test_never_runs_pull_request_code(self) -> None:
        self.assertNotIn("setup-python", self.WORKFLOW)
        self.assertNotIn("pip install", self.WORKFLOW)


class TestCallerCase(unittest.TestCase):
    """This repository calls the shared referee on its own pull requests."""

    PIN = "41e1785b224b8f2d06029e1c977545901af4c44d"  # the trial repo's pin (#914)

    def test_calls_the_pinned_referee_from_the_base_branch_and_nothing_else(self) -> None:
        path = SCRIPTS.parent / ".github" / "workflows" / "referee-caller.yml"
        workflow = yaml.safe_load(path.read_text())
        # YAML 1.1 reads the key `on` as the boolean True.
        self.assertEqual(workflow[True], {"pull_request_target": {
            "types": ["opened", "synchronize", "reopened", "labeled", "unlabeled"]}})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        # The job id `referee` gives the check name `referee / referee`.
        self.assertEqual(workflow["jobs"], {"referee": {
            "uses": f"mclbautista/t6-core/.github/workflows/referee.yml@{self.PIN}",
            "with": {"t6-core-ref": self.PIN}}})


if __name__ == "__main__":
    unittest.main()
