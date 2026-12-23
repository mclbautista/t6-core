"""Exercise `t6 check-consumer` as an app's CI would: files in, JSON and exit status out."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


def run_check(files: dict[str, str]) -> tuple[int, dict[str, list[dict[str, object]]]]:
    from t6.apps.ops.consumer import apply_allowlist, check

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        findings, exceptions = apply_allowlist(root, check(root))
    report: dict[str, list[dict[str, object]]] = {"findings": [finding.as_json() for finding in findings]}
    if exceptions:
        report["exceptions"] = [{k: v for k, v in entry.items()} for entry in exceptions]
    return (1 if findings else 0), report


def run_check_cli(files: dict[str, str]) -> tuple[int, dict[str, list[dict[str, object]]]]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "t6", "admin", "consumer-check", str(root)], capture_output=True, text=True, check=False
        )
    return result.returncode, json.loads(result.stdout)


class CheckConsumerTests(unittest.TestCase):
    def assert_flags(self, source: str, rule: str, line: int = 1) -> None:
        code, report = run_check({"app/job.py": source})
        self.assertEqual(code, 1, source)
        ((finding,),) = [report["findings"]]
        self.assertEqual((finding["rule"], finding["line"]), (rule, line))
        self.assertTrue(str(finding["file"]).endswith("app/job.py"))

    def test_clean_app_passes(self) -> None:
        code, report = run_check_cli({"app/job.py": "from t6.client import Client\nprint('hi')\n"})
        self.assertEqual((code, report), (0, {"findings": []}))

    def test_cli_reports_violation_and_exit_code(self) -> None:
        code, report = run_check_cli({"app/job.py": "import t6.domain\n"})
        self.assertEqual(code, 1)
        self.assertEqual(report["findings"][0]["rule"], "t6-import")

    def test_each_banned_host_fails(self) -> None:
        for url in (
            "https://api.notion.com/v1/pages",
            "https://openrouter.ai/api/v1/chat/completions",
            "https://api.deepseek.com/chat/completions",
            "https://api.frame.io/v4/accounts",
            "https://ims-na1.adobelogin.com/ims/token/v3",
        ):
            with self.subTest(url=url):
                self.assert_flags(f"URL = {url!r}\n", "direct-http")

    def test_each_generated_import_form_fails(self) -> None:
        for source in (
            "import t6.notion.generated\n",
            "import t6.notion.generated as g\n",
            "from t6.notion.generated import Project\n",
            "from t6.notion import generated\n",
            "import t6.integrations.notion.generated\n",
            "import t6.integrations.notion.generated as g\n",
            "from t6.integrations.notion.generated import Project\n",
            "from t6.integrations.notion import generated\n",
        ):
            with self.subTest(source=source):
                self.assert_flags(source, "adapter-import")

    def test_the_line_of_the_finding_is_reported(self) -> None:
        self.assert_flags("import os\n\nurl = 'https://api.notion.com/v1'\n", "direct-http", line=3)

    def test_other_t6_imports_and_similar_hosts_pass(self) -> None:
        code, _ = run_check(
            {
                "a.py": "from t6.client import Client\n"
                "x = 'https://notapi.notion.com.evil.test/'\ny = 'api.notion.company'\n"
            }
        )
        self.assertEqual(code, 0)

    def test_each_t6_import_other_than_client_and_verbs_fails(self) -> None:
        for source, module in (
            ("import t6", "t6"),
            ("import t6.domain", "t6.domain"),
            ("import t6.domain.deadlines as d", "t6.domain.deadlines"),
            ("from t6.domain.job_order_rules import header", "t6.domain.job_order_rules"),
            ("from t6.domain import Contact", "t6.domain"),
            ("from t6 import domain", "t6.domain"),
            ("from t6 import client, privacy", "t6.privacy"),
            ("from t6 import *", "t6"),
            ("from t6.privacy.withhold import withhold", "t6.privacy.withhold"),
            ("from t6.integrations.frameio.client import FrameioReader", "t6.integrations.frameio.client"),
            ("def f():\n    import t6.vocabulary\n", "t6.vocabulary"),
        ):
            with self.subTest(source=source):
                code, report = run_check({"app/job.py": source})
                self.assertEqual(code, 1)
                ((finding,),) = [report["findings"]]
                self.assertEqual((finding["rule"], finding["detail"]), ("t6-import", f"imports {module}"))

    def test_client_and_verbs_imports_pass(self) -> None:
        source = (
            "import t6.client\nimport t6.client as c\nimport t6.verbs\nimport t6.verbs.extra\n"
            "from t6.client import Client\nfrom t6.client.http import Transport\nfrom t6.verbs import Anything, Ring\n"
            "from t6 import client\nfrom t6 import verbs\nfrom t6 import client, verbs\nfrom . import domain\nimport t6x.domain\nimport t60\n"
        )
        self.assertEqual(run_check({"a.py": source})[0], 0)

    def test_a_t6_import_in_a_test_file_is_reported(self) -> None:
        code, report = run_check({"tests/test_rules.py": "from t6.domain.deadlines import parse\n"})
        self.assertEqual(code, 1)
        self.assertEqual([(f["rule"], f["line"]) for f in report["findings"]], [("t6-import", 1)])
        self.assertTrue(str(report["findings"][0]["file"]).endswith("tests/test_rules.py"))

    def test_a_t6_import_allowlist_entry_is_refused(self) -> None:
        entry = {"name": "migration", "file": "a.py", "rule": "t6-import", "expires": "9999-12-31"}
        code, report = run_check({"a.py": "from t6.domain import Contact", ".t6-consumer-allowlist.json": json.dumps([entry])})
        self.assertEqual(code, 1)
        self.assertEqual(sorted(f["rule"] for f in report["findings"]), ["allowlist", "t6-import"])
        self.assertIn("unknown exception rule", str(report["findings"]))

    def test_a_t6_import_entry_for_a_test_file_removes_its_findings(self) -> None:
        entry = {"name": "real api in tests", "file": "tests/support.py", "rule": "t6-import", "expires": "9999-12-31"}
        files = {
            "tests/support.py": "from t6.domain import Contact\nimport t6.apps.server\n",
            "tests/other.py": "import t6.domain\n",
            ".t6-consumer-allowlist.json": json.dumps([entry]),
        }
        code, report = run_check(files)
        self.assertEqual((code, report["exceptions"]), (1, [entry]))
        ((finding,),) = [report["findings"]]
        self.assertTrue(str(finding["file"]).endswith("tests/other.py"))
        del files["tests/other.py"]
        self.assertEqual(run_check(files), (0, {"findings": [], "exceptions": [entry]}))
        self.assertEqual(run_check_cli(files), (0, {"findings": [], "exceptions": [entry]}))

    def test_a_t6_import_entry_outside_the_top_level_tests_directory_is_invalid(self) -> None:
        for file in ("a.py", "src/tests/x.py", "tests/../a.py", "../tests/x.py", "tests", "tests.py"):
            for expires in ("9999-12-31", "never"):
                with self.subTest(file=file, expires=expires):
                    entry = {"name": "n", "file": file, "rule": "t6-import", "expires": expires}
                    code, report = run_check({"a.py": "import t6.domain\n", ".t6-consumer-allowlist.json": json.dumps([entry])})
                    self.assertEqual(code, 1)
                    self.assertEqual(sorted(f["rule"] for f in report["findings"]), ["allowlist", "t6-import"])
                    self.assertNotIn("exceptions", report)

    def test_a_test_file_exception_may_never_expire(self) -> None:
        for rule, source in (("t6-import", "import t6.domain\n"), ("direct-http", "u = 'https://api.notion.com'\n")):
            with self.subTest(rule=rule):
                entry = {"name": "standing", "file": "tests/support.py", "rule": rule, "expires": "never"}
                files = {"tests/support.py": source, ".t6-consumer-allowlist.json": json.dumps([entry])}
                self.assertEqual(run_check(files), (0, {"findings": [], "exceptions": [entry]}))

    def test_never_is_refused_outside_the_tests_directory(self) -> None:
        for file in ("app.py", "src/tests/x.py"):
            with self.subTest(file=file):
                entry = {"name": "n", "file": file, "rule": "adapter-import", "expires": "never"}
                code, report = run_check({file: "import t6.llm\n", ".t6-consumer-allowlist.json": json.dumps([entry])})
                self.assertEqual(code, 1)
                self.assertEqual(sorted(f["rule"] for f in report["findings"]), ["adapter-import", "allowlist"])

    def test_an_expired_test_file_exception_fails(self) -> None:
        entry = {"name": "old", "file": "tests/support.py", "rule": "t6-import", "expires": "2000-01-01"}
        code, report = run_check({"tests/support.py": "import t6.domain\n", ".t6-consumer-allowlist.json": json.dumps([entry])})
        self.assertEqual(code, 1)
        self.assertEqual(sorted(f["rule"] for f in report["findings"]), ["allowlist", "t6-import"])
        self.assertIn("expired", str(report["findings"]))

    def test_a_linked_test_file_does_not_excuse_app_code(self) -> None:
        for link, target in (("tests/link.py", "app.py"), ("app.py", "tests/link.py")):
            with self.subTest(link=link), tempfile.TemporaryDirectory() as tmp:
                from t6.apps.ops.consumer import apply_allowlist, check

                root = Path(tmp)
                (root / "tests").mkdir()
                (root / target).write_text("import t6.domain\n", encoding="utf-8")
                (root / link).symlink_to(root / target)
                entry = {"name": "n", "file": "tests/link.py", "rule": "t6-import", "expires": "never"}
                (root / ".t6-consumer-allowlist.json").write_text(json.dumps([entry]), encoding="utf-8")
                findings, _ = apply_allowlist(root, check(root))
                self.assertEqual([Path(f.file).relative_to(root).as_posix() for f in findings], ["app.py"])

    def test_python_dash_m_t6_module_runs_fail_in_code_and_config(self) -> None:
        for name, text in (
            ("run.py", "import subprocess\nsubprocess.run('python -m t6.server')\n"),
            ("run.py", "import subprocess\nsubprocess.run(['python', '-m', 't6.worker'])\n"),
            ("compose.yaml", "services:\n  s:\n    command: python3 -m t6.worker\n"),
            ("cmd.json", '{"cmd": ["python", "-m", "t6.bay_scanner"]}\n'),
            ("run.py", "x = 'python -m t6.client'\n"),
            ("run.py", "x = 'python -m t6.verbs'\n"),
            ("compose.yaml", "services:\n  s:\n    command: [python, -m, t6.worker]\n"),
            ("compose.yaml", "services:\n  s:\n    command:\n      - python\n      - -m\n      - t6.worker\n"),
            ("compose.yaml", "services:\n  s:\n    command: >\n      python -m\n      t6.worker\n"),
            ("compose.yaml", "services:\n  s:\n    command: python -m \\\n      t6.worker\n"),
            ("Dockerfile", 'FROM python:3.12\nCMD ["python", "-m", "t6.worker"]\n'),
            ("Dockerfile", "FROM python:3.12\nCMD python -m t6.worker\n"),
            ("app.Dockerfile", "FROM python:3.12\nRUN python -m \\\n  t6.server\n"),
            ("run.py", "x = 'python -mt6.client'\n"),
            ("run.py", "x = 'python3 -mt6.worker'\n"),
            ("run.py", "import subprocess\nsubprocess.run(['python', '-mt6.verbs'])\n"),
            ("compose.yaml", "services:\n  s:\n    command: python -mt6.worker\n"),
            ("deploy.sh", "#!/bin/sh\npython -m t6.worker\n"),
            ("deploy.sh", "#!/bin/sh\nexec python3 -mt6.client\n"),
            ("start.bash", "python -m t6.verbs\n"),
            ("deploy", "#!/bin/sh\npython -m t6.worker\n"),
            ("bin/start", "#!/usr/bin/env bash\nexec python3 -m t6.verbs\n"),
            ("bin/start", "#!/bin/zsh\npython -m t6.server\n"),
            ("deploy.zsh", "python -m t6.worker\n"),
            ("app.dockerfile", "FROM python:3.12\nCMD python -m t6.worker\n"),
            ("app.dockerfile", 'FROM python:3.12\nCMD ["python", "-m", "t6.server"]\n'),
            ("run.py", "import subprocess\nsubprocess.run(['python', '-Bm', 't6.verbs'])\n"),
            ("cmd.json", '{"cmd": ["python", "-Bm", "t6.verbs"]}\n'),
            ("run.py", "x = 'python -Bm t6.verbs'\n"),
            ("run.py", "x = 'python3 -uBm t6.client'\n"),
            ("run.py", "import subprocess\nsubprocess.run(['python', '-Im', 't6.worker'])\n"),
            ("compose.yaml", "services:\n  s:\n    command: python -Bm t6.worker\n"),
            ("deploy.sh", "#!/bin/sh\nexec python -Bmt6.worker\n"),
            ("Dockerfile", 'FROM python:3.12\nCMD ["python", "-BEm", "t6.server"]\n'),
        ):
            with self.subTest(file=name, text=text):
                code, report = run_check({name: text})
                self.assertEqual(code, 1)
                self.assertEqual([f["rule"] for f in report["findings"]], ["t6-module"])

    def test_a_multiline_module_run_reports_the_line_of_the_dash_m(self) -> None:
        text = "services:\n  s:\n    command:\n      - python\n      - -m\n      - t6.worker\n"
        code, report = run_check({"compose.yaml": text})
        self.assertEqual((code, [f["line"] for f in report["findings"]]), (1, [5]))

    def test_t6_commands_and_unrelated_modules_pass(self) -> None:
        for name, text in (
            ("run.py", "import subprocess\nsubprocess.run('t6 server run')\nsubprocess.run(['python', '-m', 't6'])\n"),
            ("run.py", "z = 'python -m pytest tests.t6_helpers'\n"),
            ("compose.yaml", "services:\n  s:\n    command: t6 worker run\n"),
            ("compose.yaml", "services:\n  s:\n    command: [python, -m, pytest]\n"),
            ("compose.yaml", "services:\n  s:\n    # command: python -m t6.worker\n    command: t6 worker run\n"),
            ("Dockerfile", 'FROM python:3.12\nCMD ["t6", "worker", "run"]\n'),
            ("deploy.sh", "#!/bin/sh\n# python -m t6.worker\npython -mpytest\nt6 worker run\n"),
            ("deploy", "#!/bin/sh\npython -Bm pytest\nt6 worker run\n"),
            ("deploy.zsh", "# python -m t6.worker\npython -Bm pytest\nt6 worker run\n"),
            ("app.dockerfile", 'FROM python:3.12\nCMD ["t6", "worker", "run"]\n'),
            ("run.py", "import subprocess\nsubprocess.run(['python', '-Bm', 'pytest'])\n"),
            ("notes", "python -m t6.worker\n"),
            ("bin/run", "#!/usr/bin/python3\nprint('python -m t6.worker')\n"),
            ("run.py", "x = 'git commit -am t6.fix'\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual(run_check({name: text}), (0, {"findings": []}))

    def test_the_cli_reports_a_python_dash_m_run(self) -> None:
        code, report = run_check_cli({"deploy.py": "CMD = 'python -m t6.server'\n"})
        self.assertEqual((code, [f["rule"] for f in report["findings"]]), (1, ["t6-module"]))

    def test_a_python_dash_m_run_can_be_allowed_until_it_expires(self) -> None:
        entry = {"name": "migration", "file": "deploy.py", "rule": "t6-module", "expires": "9999-12-31"}
        files = {"deploy.py": "CMD = 'python -m t6.server'\n", ".t6-consumer-allowlist.json": json.dumps([entry])}
        code, report = run_check(files)
        self.assertEqual((code, report["findings"]), (0, []))
        files[".t6-consumer-allowlist.json"] = json.dumps([{**entry, "expires": "2000-01-01"}])
        code, report = run_check(files)
        self.assertEqual(sorted(f["rule"] for f in report["findings"]), ["allowlist", "t6-module"])

    def test_adapter_imports_and_credentials_fail(self) -> None:
        for source in (
            "import t6.notion", "from t6 import notion", "import t6.llm.transport", "from t6.llm import config",
            "import t6.integrations.notion", "import t6.integrations.llm.transport", "from t6.integrations.llm import config",
        ):
            with self.subTest(source=source):
                self.assert_flags(source, "adapter-import")
        for key in ("T6_NOTION_TOKEN", "OPENAI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"):
            with self.subTest(key=key):
                self.assert_flags(f"token = os.environ.get({key!r})", "credential")
                code, report = run_check({"config.yaml": f"key: {key}\n"})
                self.assertEqual((code, report["findings"][0]["rule"]), (1, "credential"))

    def test_mixed_t6_import_reports_both_rules_and_cannot_bypass_allowlist(self) -> None:
        code, report = run_check({"a.py": "from t6 import domain, llm\n"})
        self.assertEqual(code, 1)
        self.assertEqual([(f["rule"], f["detail"]) for f in report["findings"]], [("adapter-import", "imports from t6"), ("t6-import", "imports t6.domain")])
        code_ok, report_ok = run_check({"a.py": "from t6 import client, llm\n"})
        self.assertEqual(code_ok, 1)
        self.assertEqual([(f["rule"], f["detail"]) for f in report_ok["findings"]], [("adapter-import", "imports from t6")])
        entry = {"name": "migration", "file": "a.py", "rule": "adapter-import", "expires": "9999-12-31"}
        code_bypass, report_bypass = run_check({"a.py": "from t6 import domain, llm\n", ".t6-consumer-allowlist.json": json.dumps([entry])})
        self.assertEqual(code_bypass, 1)
        self.assertEqual([(f["rule"], f["detail"]) for f in report_bypass["findings"]], [("t6-import", "imports t6.domain")])

    def test_every_notion_credential_name_fails(self) -> None:
        for key in ("NOTION_API_KEY", "NOTION_TOKEN", "T6_NOTION_API_KEY", "T6_NOTION_TOKEN"):
            with self.subTest(key=key):
                self.assert_flags(f"token = os.environ.get({key!r})", "credential")
                code, report = run_check({".env.example": f"{key}=\n"})
                self.assertEqual((code, [f["detail"] for f in report["findings"]]), (1, [f"references {key}"]))

    def test_a_credential_name_in_a_shell_script_or_dockerfile_passes(self) -> None:
        for name, text in (
            ("deploy.sh", "#!/bin/sh\nexport T6_NOTION_TOKEN=\"$1\"\n"),
            ("start.bash", "echo $NOTION_API_KEY\n"),
            ("deploy", "#!/usr/bin/env bash\necho $T6_NOTION_TOKEN\n"),
            ("Dockerfile", "FROM python:3.12\nENV T6_NOTION_TOKEN=x\n"),
            ("app.Dockerfile", "FROM python:3.12\nARG T6_NOTION_TOKEN\n"),
        ):
            with self.subTest(file=name):
                self.assertEqual(run_check({name: text}), (0, {"findings": []}))

    def test_a_credential_name_in_a_config_file_still_fails(self) -> None:
        code, report = run_check({"compose.yaml": "environment:\n  - T6_NOTION_TOKEN=x\n"})
        self.assertEqual((code, [f["rule"] for f in report["findings"]]), (1, ["credential"]))

    def test_look_alike_notion_names_pass(self) -> None:
        for name in ("T6_NOTION_WEBHOOK_TOKEN", "T6_NOTION_PROJECTS_DATA_SOURCE", "NOTION_TOKEN_FILE"):
            with self.subTest(name=name):
                code, _ = run_check({"a.py": f"x = os.environ.get({name!r})\n", ".env.example": f"{name}=\n"})
                self.assertEqual(code, 0)

    def test_frameio_mention_passes(self) -> None:
        self.assertEqual(run_check({"a.py": "message = 'Open in Frame.io'"})[0], 0)

    def test_allowlist_is_printed_and_expiry_enforced(self) -> None:
        entry = {"name": "migration", "file": "a.py", "rule": "adapter-import", "expires": "9999-12-31"}
        files = {"a.py": "import t6.integrations.notion", ".t6-consumer-allowlist.json": json.dumps([entry])}
        code, report = run_check(files)
        self.assertEqual((code, report["findings"], report["exceptions"]), (0, [], [entry]))
        entry["expires"] = "2000-01-01"
        files[".t6-consumer-allowlist.json"] = json.dumps([entry])
        code, report = run_check(files)
        self.assertEqual(code, 1)
        self.assertIn("expired", str(report["findings"]))
        self.assertEqual(report["exceptions"], [entry])

    def test_invalid_allowlist_fails(self) -> None:
        code, report = run_check({".t6-consumer-allowlist.json": "{}"})
        self.assertEqual((code, report["findings"][0]["rule"]), (1, "allowlist"))

    def test_docstrings_are_not_scanned(self) -> None:
        code, _ = run_check({"a.py": '"""Talks to api.notion.com through t6."""\n\n\ndef f():\n    """See openrouter.ai."""\n'})
        self.assertEqual(code, 0)

    def test_virtualenv_and_cache_directories_are_skipped(self) -> None:
        code, _ = run_check({".venv/lib/x.py": "u = 'https://api.notion.com'\n", "ok.py": "pass\n"})
        self.assertEqual(code, 0)

    def test_a_file_that_cannot_be_parsed_is_reported(self) -> None:
        code, report = run_check({"broken.py": "def (:\n"})
        self.assertEqual(code, 1)
        self.assertEqual(report["findings"][0]["rule"], "unreadable")

    def test_a_missing_path_cannot_run(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "t6", "admin", "consumer-check", "/no/such/dir"], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
