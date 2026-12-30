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

# Split synthetic home-path literals so CI's static local-path leak scan stays strict.
_LH = "/ho" + "me"
_MH = "/Us" + "ers"
_WH = "C:\\Us" + "ers"
_WH_F = "C:/Us" + "ers"
_WH_LC = "c:\\us" + "ers"
_UU = "/us" + "ers"


class TestPackagingConfig(unittest.TestCase):
    def test_pyproject_bundles_schema_and_citation(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        wheel = data["tool"]["hatch"]["build"]["targets"]["wheel"]
        sdist = data["tool"]["hatch"]["build"]["targets"]["sdist"]
        self.assertNotIn("force-include", wheel)
        hook = (ROOT / "hatch_build.py").read_text(encoding="utf-8")
        self.assertIn("schemas/receipt-2.1.schema.json", hook)
        self.assertIn("jittest/schemas/receipt-2.1.schema.json", hook)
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
            (f"{_LH}/alice/work/repo", f"{USER_DIR_MASK}/work/repo"),
            (f"{_MH}/bob/projects/app", f"{USER_DIR_MASK}/projects/app"),
            (f"/System/Volumes/Data{_LH}/runner/work/demo", f"{USER_DIR_MASK}/work/demo"),
            (f"{_WH_F}/carol/dev/repo", f"{USER_DIR_MASK}/dev/repo"),
            ("C:\\Users\\dave\\dev\\repo", f"{USER_DIR_MASK}\\dev\\repo"),
            (f"https://github.com{_UU}/octocat", f"https://github.com{_UU}/octocat"),
            (f"https://example.com{_LH}/page", f"https://example.com{_LH}/page"),
            (f"https://example.com/{_LH}/alice/page", f"https://example.com/{_LH}/alice/page"),
            (f"https://example.com/redirect?path={_LH}/alice/repo", f"https://example.com/redirect?path={USER_DIR_MASK}/repo"),
            (f"{_LH}/alice?token=1", f"{USER_DIR_MASK}?token=1"),
            (r"C:\\Users\\alice\\repo", USER_DIR_MASK + r"\\repo"),
            (repr(f"{_WH}\\alice\\repo"), repr(USER_DIR_MASK + r"\repo")),
            (f"file://{_LH}/eve/repo/x.py", f"file://{USER_DIR_MASK}/repo/x.py"),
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
                "linux_path": f"{_LH}/alice/.venv/bin/python",
                "macos_path": f"{_MH}/bob/venv/bin/python",
                "win_path": "C:\\Users\\carol\\venv\\python.exe",
                "nested": {"list": [f"{_LH}/dave/cache"]},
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
            self.assertNotIn(f"{_LH}/alice", json.dumps(signed["base_execution"]["environment"]))
            self.assertNotIn(f"{_MH}/bob", json.dumps(signed["head_execution"]["environment"]))
            self.assertNotIn(f"{_WH_F}/carol", json.dumps(signed["base_execution"]["environment"]))
            self.assertNotIn(f"{_LH}/dave", json.dumps(signed["base_execution"]["environment"]))
            self.assertIn(USER_DIR_MASK, signed["base_execution"]["environment"]["linux_path"])
            artifact = signed["attempt_census"]["candidates"][0]["artifact"]
            self.assertIsNotNone(artifact)
            home_str = str(Path.home())
            if len(home_str) > 3:
                self.assertNotIn(home_str.replace("\\", "/"), artifact)
                self.assertNotIn(home_str, signed["provenance"]["repo_path"])

            # Case-insensitive Windows home path with spaces must scrub completely.
            fake_home = Path(f"{_WH}\\First Last")
            with patch("jittest.redact.Path.home", return_value=fake_home):
                self.assertEqual(
                    redact_paths(f"{_WH_LC}\\first last\\repo\\app.py"),
                    USER_DIR_MASK + r"\repo\app.py",
                )
                self.assertEqual(
                    redact_paths(r"c:\\users\\first last\\repo\\app.py"),
                    USER_DIR_MASK + r"\\repo\\app.py",
                )

            # Verify refusal receipt also scrubs home paths in repo_path, refusal, and phases.
            ref_signed = verify.make_refusal_receipt(
                repo_path=Path(f"{_LH}/runner/work/demo"),
                base_ref=base,
                head_ref=head,
                test_file_path=None,
                refusal=verify.RefusalReason(
                    code="environment_not_ready",
                    message=f"missing dep in {_LH}/alice/venv",
                    details="file C:\\Users\\bob\\req.txt",
                ),
                sbx_plan=SandboxPlan(backend="none", mode="required"),
                signing_key_path=tmp / "key.pem",
                verification_phases=[{"phase": "readiness", "reason": f"{_MH}/carol/bad"}],
            )
            self.assertEqual(ref_signed["provenance"]["repo_path"], f"{USER_DIR_MASK}/work/demo")
            self.assertNotIn(f"{_LH}/alice", ref_signed["refusal"]["message"])
            self.assertNotIn(f"{_WH_F}/bob", ref_signed["refusal"]["details"])
            self.assertNotIn(f"{_MH}/carol", json.dumps(ref_signed["verification_phases"]))


class TestActionHardening(unittest.TestCase):
    def test_is_test_file_precision(self):
        for yes in (
            "test_basic.py",
            "app_test.py",
            "tests/helper.py",
            "tests/nested/helper.py",
            "pkg/tests/helper.py",
            "tests\\helper.py",
            "tests/docs/test_links.py",
        ):
            with self.subTest(path=yes):
                self.assertTrue(action.is_test_file(yes))
        for no in (
            "my_tests/foo.py",
            "src/contests/utils.py",
            "docs/tests/guide.py",
            "docs/tests/test_guide.py",
            "docs/test_example.py",
            "docs/tests/guide.md",
            "app.py",
            "README.md",
        ):
            with self.subTest(path=no):
                self.assertFalse(action.is_test_file(no))

    def test_refused_invalid_receipt_in_refusal_dispositions(self):
        self.assertIn("refused_invalid_receipt", action.REFUSAL_DISPOSITIONS)

    def test_real_verify_receipt_rejects_unconfined_when_required(self):
        from jittest.receipt import get_repo_canonical, sign_evidence

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            test_file = tmp / "tests" / "test_x.py"
            test_file.parent.mkdir()
            test_file.write_text("def test_ok(): assert True\n", encoding="utf-8")
            import hashlib
            ex = {
                "outcome": "PASS", "failure_kind": "none", "exit_code": 0,
                "stdout_sha256": "0" * 64, "stderr_sha256": "0" * 64, "environment": {},
            }
            unconfined = {
                "schema_version": "2.1", "tool": "jittest verify", "verdict": "proven_catch",
                "proven_catch": True, "disposition": "catching", "refusal": None,
                "provenance": {
                    "repo_path": ".", "repo_canonical": get_repo_canonical(tmp),
                    "base_sha": "a" * 40, "head_sha": "b" * 40, "test_file_name": "test_x.py",
                    "test_file_sha256": hashlib.sha256(test_file.read_bytes()).hexdigest(),
                    "tool_commit_sha": "d" * 40, "rel_path": ".",
                },
                "sandbox": {"mode": "off", "backend": "none", "isolated": False, "network_denied": False, "notes": []},
                "base_execution": ex,
                "head_execution": {**ex, "outcome": "FAIL", "exit_code": 1, "failure_kind": "assertion"},
                "verification_phases": [
                    {"phase": ph, "revision": "b" * 40, "test_sha256": hashlib.sha256(test_file.read_bytes()).hexdigest(),
                     "outcome": "FAIL", "failure_kind": "assertion"}
                    for ph in ("head", "head_rerun_2")
                ],
                "rerun_agreement": True, "wall_clock_s": 0.1, "provider_cost_usd": 0.0,
            }
            signed = sign_evidence(unconfined, key_path=tmp / "k.pem")
            with (
                patch.dict(os.environ, {"JITTEST_BASE": "a" * 40, "JITTEST_HEAD": "b" * 40, "GITHUB_EVENT_NAME": "push"}),
                patch("jittest.action._resolve_commit", side_effect=lambda _r, ref: ref),
                patch("jittest.action.get_changed_files", return_value=["tests/test_x.py"]),
                patch("jittest.action.plan_sandbox", return_value=SandboxPlan(backend="docker", mode="required")),
                patch("jittest.action.verify_test", return_value=(signed, 0)),
                patch("jittest.action.upsert_pr_comment", return_value="ok") as comment,
            ):
                code = action.run_action(
                    repo_path=tmp, sandbox_override="required", policy="block-on-refusal", output_dir=tmp / "out"
                )
            self.assertEqual(code, 1)
            self.assertIn("refused_invalid_receipt", comment.call_args.args[0])
            self.assertIn("**Proven Catches**: 0", comment.call_args.args[0])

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

            # A PR that ONLY deletes a test file: block-on-refusal=0 (not a refusal), strict=1 (0 proven catches).
            (repo / "test_only_del.py").write_text("def test_t(): assert True\n", encoding="utf-8")
            git("add", "test_only_del.py")
            git("commit", "-qm", "add-del")
            del_base = git("rev-parse", "HEAD")
            (repo / "test_only_del.py").unlink()
            git("add", "-A")
            git("commit", "-qm", "only-del")
            del_head = git("rev-parse", "HEAD")
            with (
                patch.dict(os.environ, {"JITTEST_BASE": del_base, "JITTEST_HEAD": del_head, "GITHUB_EVENT_NAME": "push"}),
                patch("jittest.action.upsert_pr_comment", return_value="ok"),
            ):
                self.assertEqual(
                    action.run_action(repo_path=repo, sandbox_override="off", policy="block-on-refusal", output_dir=tmp / "out_del1"),
                    0,
                )
                self.assertEqual(
                    action.run_action(repo_path=repo, sandbox_override="off", policy="strict", output_dir=tmp / "out_del2"),
                    1,
                )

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

            # Custom JITTEST_API_BASE with built-in provider must NOT suggest ANTHROPIC_API_KEY.
            ant_cfg = cli.load_config(repo, overrides={"model": "anthropic/claude-sonnet-4-5"})
            with (
                patch("jittest.cli.load_config", return_value=ant_cfg),
                patch.dict(os.environ, {**base_env, "JITTEST_API_BASE": "https://proxy.example.com/v1", "ANTHROPIC_API_KEY": "sk" + "-ant-unused"}, clear=True),
                patch("jittest.sandbox.detect_backend", return_value="none"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    cli._cmd_doctor(type("Args", (), {"repo": str(repo)})())
                out = buf.getvalue()
            self.assertNotIn("ANTHROPIC_API_KEY", out)
            self.assertIn("[warn] model API key (JITTEST_API_KEY)", out)

            # Local ollama does not require an API key.
            ol_cfg = cli.load_config(repo, overrides={"model": "ollama/llama3"})
            with (
                patch("jittest.cli.load_config", return_value=ol_cfg),
                patch.dict(os.environ, base_env, clear=True),
                patch("jittest.sandbox.detect_backend", return_value="none"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    cli._cmd_doctor(type("Args", (), {"repo": str(repo)})())
                out = buf.getvalue()
            self.assertIn("[ok  ] model API key not required for local ollama", out)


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
