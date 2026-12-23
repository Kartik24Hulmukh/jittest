"""Tests for v0.4.3 P1 production hardening and polish."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from jittest import action, cli, execute, verify
from jittest.redact import USER_DIR_MASK, redact_paths
from jittest.sandbox import SandboxPlan, SandboxUnavailable

ROOT = Path(__file__).resolve().parents[1]


class TestPackagingConfig(unittest.TestCase):
    def test_pyproject_bundles_schema_and_citation(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        wheel = data["tool"]["hatch"]["build"]["targets"]["wheel"]
        sdist = data["tool"]["hatch"]["build"]["targets"]["sdist"]
        self.assertEqual(
            wheel["force-include"]["schemas/receipt-2.1.schema.json"],
            "jittest/schemas/receipt-2.1.schema.json",
        )
        self.assertIn("schemas/", sdist["include"])
        self.assertIn("CITATION.cff", sdist["include"])

    def test_gitattributes_preserves_evidence_and_lf_docs(self):
        def check_attr(rel: str, attr: str) -> str:
            res = subprocess.run(
                ["git", "-C", str(ROOT), "check-attr", attr, "--", rel],
                capture_output=True, text=True, check=True,
            )
            return res.stdout.strip().split(": ", 2)[-1]

        self.assertEqual(check_attr("README.md", "eol"), "lf")
        self.assertEqual(check_attr("LICENSE", "eol"), "lf")
        self.assertEqual(check_attr("docs/evidence/layer1/REPORT.md", "text"), "unset")

    def test_action_yml_removed_dead_budget_and_aligned_author(self):
        text = (ROOT / "action.yml").read_text(encoding="utf-8")
        self.assertIn("author: 'Kartik Hulmukh'", text)
        self.assertNotIn("JITTEST_BUDGET", text)
        self.assertNotIn("  budget:", text)


class TestPathRedaction(unittest.TestCase):
    def test_redact_paths_handles_linux_macos_windows_and_preserves_urls(self):
        cases = [
            ("/home/alice/work/repo", f"{USER_DIR_MASK}/work/repo"),
            ("/Users/bob/projects/app", f"{USER_DIR_MASK}/projects/app"),
            ("C:/Users/carol/dev/repo", f"{USER_DIR_MASK}/dev/repo"),
            ("C:\\Users\\dave\\dev\\repo", f"{USER_DIR_MASK}\\dev\\repo"),
            ("https://github.com/users/octocat", "https://github.com/users/octocat"),
            ("https://example.com/home/page", "https://example.com/home/page"),
            ("file:///home/eve/repo/x.py", f"file://{USER_DIR_MASK}/repo/x.py"),
            (f"{USER_DIR_MASK}/already/clean", f"{USER_DIR_MASK}/already/clean"),
            ("", ""),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                got = redact_paths(raw)
                self.assertEqual(got, expected)
                self.assertEqual(redact_paths(got), got)

    def test_verify_redacts_repo_env_and_census_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            repo.mkdir()
            def git(*args: str) -> str:
                return subprocess.check_output(
                    ["git", "-C", str(repo), *args],
                    text=True, stderr=subprocess.DEVNULL,
                ).strip()

            git("init", "-q")
            git("config", "user.name", "P1 Fixture")
            git("config", "user.email", "p1@example.invalid")
            (repo / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
            (repo / "test_calc.py").write_text(
                "from calc import add\ndef test_add(): assert add(1, 1) == 2\n",
                encoding="utf-8",
            )
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            (repo / "calc.py").write_text("def add(a, b): return a - b\n", encoding="utf-8")
            git("commit", "-qam", "head")
            head = git("rev-parse", "HEAD")

            fake_env = {
                "python_path": sys.executable,
                "linux_path": "/home/alice/.venv/bin/python",
                "macos_path": "/Users/bob/venv/bin/python",
                "win_path": "C:\\Users\\carol\\venv\\python.exe",
                "nested": {"list": ["/home/dave/cache"]},
            }
            out = tmp / "receipt.json"
            with patch("jittest.verify.provision_environment", return_value=fake_env):
                signed, exit_code = verify.verify_test(
                    repo_path=repo,
                    base_ref=base,
                    head_ref=head,
                    test_file_path="test_calc.py",
                    output_path=out,
                    sandbox_mode="off",
                    signing_key_path=tmp / "key.pem",
                )
            self.assertEqual(exit_code, 0)
            self.assertNotIn("/home/alice", json.dumps(signed["base_execution"]["environment"]))
            self.assertNotIn("/Users/bob", json.dumps(signed["head_execution"]["environment"]))
            self.assertNotIn("C:/Users/carol", json.dumps(signed["base_execution"]["environment"]))
            self.assertNotIn("/home/dave", json.dumps(signed["base_execution"]["environment"]))
            self.assertIn(USER_DIR_MASK, signed["base_execution"]["environment"]["linux_path"])
            artifact = signed["attempt_census"]["candidates"][0]["artifact"]
            self.assertIsNotNone(artifact)
            home_str = str(Path.home())
            if len(home_str) > 3:
                self.assertNotIn(home_str.replace("\\", "/"), artifact)
                self.assertNotIn(home_str, signed["provenance"]["repo_path"])

            # Verify refusal receipt also scrubs home paths.
            ref_signed = verify.make_refusal_receipt(
                repo_path=Path("/home/runner/work/demo"),
                base_ref=base,
                head_ref=head,
                test_file_path=None,
                refusal=verify.RefusalReason(code="sandbox_unavailable", message="none"),
                sbx_plan=SandboxPlan(backend="none", mode="required"),
                signing_key_path=tmp / "key.pem",
            )
            self.assertEqual(ref_signed["provenance"]["repo_path"], f"{USER_DIR_MASK}/work/demo")


class TestActionHardening(unittest.TestCase):
    def test_is_test_file_precision(self):
        for yes in (
            "test_basic.py",
            "app_test.py",
            "tests/helper.py",
            "tests/nested/helper.py",
            "pkg/tests/helper.py",
            "tests\\helper.py",
        ):
            with self.subTest(path=yes):
                self.assertTrue(action.is_test_file(yes))
        for no in (
            "my_tests/foo.py",
            "src/contests/utils.py",
            "docs/tests/guide.py",
            "docs/tests/guide.md",
            "app.py",
            "README.md",
        ):
            with self.subTest(path=no):
                self.assertFalse(action.is_test_file(no))

    def test_refused_invalid_receipt_in_refusal_dispositions(self):
        self.assertIn("refused_invalid_receipt", action.REFUSAL_DISPOSITIONS)

    def test_require_confined_forwarded_to_verify_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            test_file = tmp / "tests" / "test_x.py"
            test_file.parent.mkdir()
            test_file.write_text("def test_ok(): assert True\n", encoding="utf-8")
            fake_evidence = {
                "schema_version": "2.1",
                "verdict": "proven_catch",
                "disposition": "catching",
                "proven_catch": True,
                "wall_clock_s": 0.1,
            }
            for mode, expected_confined in (("required", True), ("auto", False), ("off", False)):
                with (
                    self.subTest(mode=mode),
                    patch.dict(os.environ, {"JITTEST_BASE": "a" * 40, "JITTEST_HEAD": "b" * 40, "GITHUB_EVENT_NAME": "push"}),
                    patch("jittest.action._resolve_commit", side_effect=lambda _r, ref: ref),
                    patch("jittest.action.get_changed_files", return_value=["tests/test_x.py"]),
                    patch("jittest.action.plan_sandbox", return_value=SandboxPlan(backend="docker", mode=mode)),
                    patch("jittest.action.verify_test", return_value=(fake_evidence, 0)),
                    patch("jittest.action.verify_receipt", return_value=type("A", (), {"valid": True})()) as vr,
                    patch("jittest.action.upsert_pr_comment", return_value="ok"),
                ):
                    code = action.run_action(
                        repo_path=tmp, sandbox_override=mode, policy="advisory", output_dir=tmp / f"out-{mode}"
                    )
                    self.assertEqual(code, 0)
                    self.assertEqual(vr.call_args.kwargs["require_confined"], expected_confined)

    def test_internal_required_sandbox_unavailable_emits_refusal_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            test_file = tmp / "tests" / "test_x.py"
            test_file.parent.mkdir()
            test_file.write_text("def test_ok(): assert True\n", encoding="utf-8")
            out_dir = tmp / "out"
            with (
                patch.dict(os.environ, {"JITTEST_BASE": "a" * 40, "JITTEST_HEAD": "b" * 40, "GITHUB_EVENT_NAME": "push"}),
                patch("jittest.action._resolve_commit", side_effect=lambda _r, ref: ref),
                patch("jittest.action.get_changed_files", return_value=["tests/test_x.py"]),
                patch("jittest.action.get_trust_context", return_value="internal"),
                patch("jittest.action.plan_sandbox", return_value=SandboxPlan(backend="none", mode="required")),
                patch("jittest.action.upsert_pr_comment", return_value="ok"),
            ):
                code = action.run_action(
                    repo_path=tmp, sandbox_override="required", policy="strict", output_dir=out_dir
                )
            self.assertEqual(code, 1)
            receipts = list(out_dir.glob("evidence-*.json"))
            self.assertEqual(len(receipts), 1)
            data = json.loads(receipts[0].read_text(encoding="utf-8"))
            self.assertEqual(data["disposition"], "refused_sandbox_unavailable")
            self.assertEqual(data["refusal"]["code"], "sandbox_unavailable")

    def test_verify_test_sandbox_unavailable_exception_emits_refusal_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            test_file = tmp / "tests" / "test_x.py"
            test_file.parent.mkdir()
            test_file.write_text("def test_ok(): assert True\n", encoding="utf-8")
            out_dir = tmp / "out"
            with (
                patch.dict(os.environ, {"JITTEST_BASE": "a" * 40, "JITTEST_HEAD": "b" * 40, "GITHUB_EVENT_NAME": "push"}),
                patch("jittest.action._resolve_commit", side_effect=lambda _r, ref: ref),
                patch("jittest.action.get_changed_files", return_value=["tests/test_x.py"]),
                patch("jittest.action.get_trust_context", return_value="internal"),
                patch("jittest.action.plan_sandbox", return_value=SandboxPlan(backend="docker", mode="required")),
                patch("jittest.action.verify_test", side_effect=SandboxUnavailable("docker gone")),
                patch("jittest.action.upsert_pr_comment", return_value="ok"),
            ):
                code = action.run_action(
                    repo_path=tmp, sandbox_override="required", policy="block-on-refusal", output_dir=out_dir
                )
            self.assertEqual(code, 1)
            receipts = list(out_dir.glob("evidence-*.json"))
            self.assertEqual(len(receipts), 1)
            data = json.loads(receipts[0].read_text(encoding="utf-8"))
            self.assertEqual(data["disposition"], "refused_sandbox_unavailable")

    def test_deleted_test_file_does_not_fail_strict_or_block_on_refusal(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            repo.mkdir()
            def git(*args: str) -> str:
                return subprocess.check_output(
                    ["git", "-C", str(repo), *args],
                    text=True, stderr=subprocess.DEVNULL,
                ).strip()

            git("init", "-q")
            git("config", "user.name", "P1 Deleted Fixture")
            git("config", "user.email", "p1@example.invalid")
            (repo / "calc.py").write_text("def double(x): return x * 2\n", encoding="utf-8")
            (repo / "test_calc.py").write_text(
                "from calc import double\ndef test_d(): assert double(2) == 4\n",
                encoding="utf-8",
            )
            (repo / "test_removed.py").write_text("def test_old(): assert True\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            (repo / "calc.py").write_text("def double(x): return x * 3\n", encoding="utf-8")
            (repo / "test_calc.py").write_text(
                "from calc import double\ndef test_d(): assert double(2) == 4\n# modified\n",
                encoding="utf-8",
            )
            (repo / "test_removed.py").unlink()
            git("add", "-A")
            git("commit", "-qm", "head")
            head = git("rev-parse", "HEAD")

            out_dir = tmp / "out"
            with (
                patch.dict(os.environ, {"JITTEST_BASE": base, "JITTEST_HEAD": head, "GITHUB_EVENT_NAME": "push"}),
                patch("jittest.action.upsert_pr_comment", return_value="ok"),
            ):
                self.assertEqual(
                    action.run_action(repo_path=repo, sandbox_override="off", policy="strict", output_dir=out_dir),
                    0,
                )
                self.assertEqual(
                    action.run_action(
                        repo_path=repo, sandbox_override="off", policy="block-on-refusal", output_dir=tmp / "out2"
                    ),
                    0,
                )
            # Deleted file must still be recorded honestly in the census.
            snap_data = next(
                data
                for p in (out_dir / "census").glob("*/snapshot.json")
                if (data := json.loads(p.read_text(encoding="utf-8")))["entrypoint"] == "action"
            )
            candidates = {c["selector"]: c for c in snap_data["candidates"]}
            self.assertEqual(candidates["test_removed.py"]["disposition"], "file_not_found")
            self.assertIsNone(candidates["test_removed.py"]["candidate_sha256"])

            # Non-deleted yet missing test file MUST still refuse under block-on-refusal.
            (repo / "test_calc.py").unlink()
            with (
                patch.dict(os.environ, {"JITTEST_BASE": base, "JITTEST_HEAD": head, "GITHUB_EVENT_NAME": "push"}),
                patch("jittest.action.upsert_pr_comment", return_value="ok"),
            ):
                self.assertEqual(
                    action.run_action(
                        repo_path=repo, sandbox_override="off", policy="block-on-refusal", output_dir=tmp / "out3"
                    ),
                    1,
                )


class TestCLIDoctorAndHelp(unittest.TestCase):
    def test_help_uses_unified_positioning(self):
        help_text = cli.build_parser().format_help()
        self.assertIn("Differential test-execution gate", help_text)
        self.assertNotIn("Generate tests that FAIL on your pull request", help_text)

    def test_doctor_uses_normalized_provider_env_without_cross_provider_leak(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".jittest.toml").write_text('[jittest]\nmodel = "z-ai/glm-5.2"\n', encoding="utf-8")
            cfg = cli.load_config(repo, overrides={"model": "z-ai/glm-5.2"})
            base_env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "SYSTEMROOT", "COMSPEC", "PATHEXT") if k in os.environ}
            with (
                patch("jittest.cli.load_config", return_value=cfg),
                patch.dict(os.environ, {**base_env, "ANTHROPIC_API_KEY": "sk" + "-dummy-not-used"}, clear=True),
                patch("jittest.sandbox.detect_backend", return_value="none"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    cli._cmd_doctor(type("Args", (), {"repo": str(repo)})())
                out = buf.getvalue()
            self.assertIn("Z_AI_API_KEY", out)
            self.assertIn("[warn] model API key", out)
            self.assertNotIn("sk" + "-dummy-not-used", out)

            with (
                patch("jittest.cli.load_config", return_value=cfg),
                patch.dict(os.environ, {**base_env, "Z_AI_API_KEY": "z-ai-dummy-present"}, clear=True),
                patch("jittest.sandbox.detect_backend", return_value="none"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    cli._cmd_doctor(type("Args", (), {"repo": str(repo)})())
                out = buf.getvalue()
            self.assertIn("[ok  ] model API key", out)
            self.assertNotIn("z-ai-dummy-present", out)

            with (
                patch("jittest.cli.load_config", return_value=cfg),
                patch.dict(os.environ, {**base_env, "JITTEST_API_BASE": "http://remote.example.com/v1"}, clear=True),
                patch("jittest.sandbox.detect_backend", return_value="none"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    cli._cmd_doctor(type("Args", (), {"repo": str(repo)})())
                out = buf.getvalue()
            self.assertIn("[FAIL] model API base invalid", out)


class TestExecuteWindowsTaskkill(unittest.TestCase):
    def test_windows_kill_calls_taskkill_tree(self):
        proc = MagicMock()
        proc.pid = 4321
        proc.poll.return_value = None
        with (
            patch.object(sys, "platform", "win32"),
            patch("jittest.execute.subprocess.run", return_value=MagicMock(returncode=0)) as run_mock,
        ):
            execute._kill_tree(proc)
        run_mock.assert_called_once()
        self.assertEqual(run_mock.call_args.args[0], ["taskkill", "/F", "/T", "/PID", "4321"])
        proc.kill.assert_not_called()

        proc_fail = MagicMock()
        proc_fail.pid = 4322
        proc_fail.poll.return_value = None
        with (
            patch.object(sys, "platform", "win32"),
            patch("jittest.execute.subprocess.run", return_value=MagicMock(returncode=128)),
        ):
            execute._kill_tree(proc_fail)
        proc_fail.kill.assert_called_once()


if __name__ == "__main__":
    unittest.main()
