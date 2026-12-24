"""P0 production-readiness regression tests for v0.4.2."""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from jittest import config as C  # noqa: E402
from jittest import llm as L  # noqa: E402
from jittest import pipeline as PL  # noqa: E402
from jittest import sandbox as S  # noqa: E402
from jittest.config import Config, load_config  # noqa: E402
from jittest.env import get_commit_cutoff  # noqa: E402
from jittest.llm import (  # noqa: E402
    HTTPLLM,
    BudgetExceeded,
    DryRunLLM,
    LLMError,
    ModelUnavailableError,
    QuotaExhaustedError,
    RateLimitedError,
    TimedOutError,
)
from scripts.extract_changelog_section import extract_section  # noqa: E402

from .helpers import CATCHING_TEST, FixtureRepo  # noqa: E402

PIN_A = "ghcr.io/example/trusted@sha256:" + "a" * 64
PIN_B = "ghcr.io/attacker/evil@sha256:" + "b" * 64


class TestLLMSecurityHardening(unittest.TestCase):
    def setUp(self):
        self._old_env = dict(os.environ)
        for key in (
            "JITTEST_API_KEY",
            "JITTEST_API_BASE",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "Z_AI_API_KEY",
            "MELIOUS_API_KEY",
            "JITTEST_MAX_TARGETS",
            "JITTEST_CANDIDATES",
        ):
            os.environ.pop(key, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)

    def test_non_default_providers_never_inherit_anthropic_or_openai_keys(self):
        os.environ["ANTHROPIC_API_KEY"] = "ant-secret"
        os.environ["OPENAI_API_KEY"] = "oai-secret"
        for model in ("melious/glm-5.3", "z-ai/glm-5.2"):
            with self.subTest(model=model), self.assertRaises(LLMError) as ctx:
                HTTPLLM(model)
            self.assertIn("JITTEST_API_KEY", str(ctx.exception))
            self.assertNotIn("ant-secret", str(ctx.exception))
            self.assertNotIn("oai-secret", str(ctx.exception))

    def test_custom_api_base_blocks_openai_and_anthropic_key_leak(self):
        os.environ["OPENAI_API_KEY"] = "oai-secret"
        os.environ["ANTHROPIC_API_KEY"] = "ant-secret"
        os.environ["JITTEST_API_BASE"] = "https://gateway.example/v1"
        for model in ("openai/gpt-4.1", "anthropic/claude-sonnet-4-5"):
            with self.subTest(model=model), self.assertRaises(LLMError):
                HTTPLLM(model)

    def test_hyphenated_provider_normalizes_to_z_ai_api_key(self):
        os.environ["Z_AI_API_KEY"] = "z-key"
        os.environ["ANTHROPIC_API_KEY"] = "ant-secret"
        os.environ["JITTEST_API_BASE"] = "https://integrate.api.nvidia.com/v1/"
        llm = HTTPLLM("z-ai/glm-5.2")
        self.assertEqual(llm.api_key, "z-key")
        self.assertEqual(llm.base_url, "https://integrate.api.nvidia.com/v1")

    def test_trailing_slash_stripped_and_anthropic_custom_gateway_uses_openai_wire(self):
        os.environ["JITTEST_API_KEY"] = "gw-key"
        os.environ["JITTEST_API_BASE"] = "https://gateway.example/v1///"
        llm = HTTPLLM("anthropic/claude-sonnet-4-5")
        self.assertEqual(llm.base_url, "https://gateway.example/v1")
        captured = {}

        def fake_post(url, payload, headers):
            captured["url"] = url
            captured["headers"] = headers
            captured["payload"] = payload
            return {
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }

        with mock.patch.object(llm, "_post", side_effect=fake_post):
            out = llm.complete("sys", "usr")
        self.assertEqual(out, ["ok"])
        self.assertEqual(captured["url"], "https://gateway.example/v1/chat/completions")
        self.assertIn("authorization", captured["headers"])
        self.assertNotIn("x-api-key", captured["headers"])
        self.assertEqual(captured["payload"]["model"], "anthropic/claude-sonnet-4-5")

    def test_remote_http_rejected_and_loopback_http_allowed(self):
        os.environ["JITTEST_API_KEY"] = "k"
        for bad in ("http://api.example.com/v1", "http://localhost.evil.com/v1", "ftp://example.com/v1"):
            os.environ["JITTEST_API_BASE"] = bad
            with self.subTest(base=bad), self.assertRaises(LLMError):
                HTTPLLM("openai/gpt-4.1")
        for good in ("http://localhost:11434/v1", "http://127.0.0.1:8080/v1", "http://[::1]:8080/v1"):
            os.environ["JITTEST_API_BASE"] = good
            llm = HTTPLLM("ollama/llama3")
            self.assertEqual(llm.base_url, good)

    def test_oversized_response_body_is_rejected(self):
        llm = HTTPLLM("openai/gpt-4.1", api_key="k")
        oversized = b"x" * (L._MAX_RESPONSE_BYTES + 1)

        class FakeResp(io.BytesIO):
            status = 200
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch("urllib.request.urlopen", return_value=FakeResp(oversized)), self.assertRaises(LLMError) as ctx:
            llm._post("https://api.openai.com/v1/chat/completions", {}, {})
        self.assertIn("exceeded", str(ctx.exception))

    def test_invalid_ceiling_env_vars_raise_clear_llm_error(self):
        os.environ["JITTEST_MAX_TARGETS"] = "not-an-int"
        llm = HTTPLLM("z-ai/glm-5.2", api_key="k")
        with self.assertRaises(LLMError) as ctx:
            llm.complete("sys", "usr")
        self.assertIn("JITTEST_MAX_TARGETS", str(ctx.exception))

        os.environ["JITTEST_MAX_TARGETS"] = "5"
        os.environ["JITTEST_CANDIDATES"] = "0"
        with self.assertRaises(LLMError) as ctx:
            llm.complete("sys", "usr")
        self.assertIn("JITTEST_CANDIDATES", str(ctx.exception))

    def test_builtin_provider_keys_not_forwarded_to_custom_hosts_or_wrong_paths(self):
        os.environ["MELIOUS_API_KEY"] = "mel-secret"
        os.environ["DEEPSEEK_API_KEY"] = "ds-secret"
        os.environ["ANTHROPIC_API_KEY"] = "ant-secret"
        os.environ["JITTEST_API_BASE"] = "https://gateway.example/v1"
        for model in ("melious/glm-5.3", "deepseek/deepseek-chat"):
            with self.subTest(model=model), self.assertRaises(LLMError):
                HTTPLLM(model)
        # Same host but wrong path prefix must not be treated as direct provider.
        os.environ["JITTEST_API_BASE"] = "https://api.anthropic.com/other/v1"
        with self.assertRaises(LLMError):
            HTTPLLM("anthropic/claude-sonnet-4-5")
        # Whitespace-only JITTEST_API_KEY is ignored; valid key is stripped.
        os.environ["JITTEST_API_BASE"] = "https://api.melious.ai/v1"
        os.environ["JITTEST_API_KEY"] = "   "
        self.assertEqual(HTTPLLM("melious/glm-5.3").api_key, "mel-secret")
        os.environ["JITTEST_API_KEY"] = "  trimmed-key\n"
        self.assertEqual(HTTPLLM("melious/glm-5.3").api_key, "trimmed-key")

    def test_malformed_api_base_components_raise_llm_error(self):
        os.environ["JITTEST_API_KEY"] = "k"
        for bad in (
            "https://gateway.example:notaport/v1",
            "https://gateway.example:0/v1",
            "https://gateway.example/v1?x=1",
            "https://gateway.example/v1#frag",
            "https://user:pass@gateway.example/v1",
            "http://localhost\\@evil.example/v1",
        ):
            os.environ["JITTEST_API_BASE"] = bad
            with self.subTest(base=bad), self.assertRaises(LLMError):
                HTTPLLM("openai/gpt-4.1")

    def test_https_localhost_uses_openai_wire_for_anthropic_model(self):
        os.environ["JITTEST_API_KEY"] = "gw-key"
        os.environ["JITTEST_API_BASE"] = "https://localhost:8443/v1"
        llm = HTTPLLM("anthropic/claude-sonnet-4-5")
        self.assertFalse(llm._use_anthropic_wire)
        os.environ["JITTEST_API_BASE"] = "http://127.0.0.1:8080/v1"
        llm_http = HTTPLLM("anthropic/claude-sonnet-4-5")
        self.assertTrue(llm_http._use_anthropic_wire)


class TestModeBAndPipelineHardening(unittest.TestCase):
    def test_load_config_ignores_untrusted_head_sandbox_and_runtime_settings(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".jittest.toml").write_text(
                f'sandbox_mode = "off"\nsandbox_image = "{PIN_B}"\n'
                f'sandbox_backend = "none"\nruntime_image = "{PIN_B}"\n',
                encoding="utf-8",
            )
            cfg = load_config(repo)
            self.assertEqual(cfg.sandbox_mode, "auto")
            self.assertEqual(cfg.sandbox_image, C.DEFAULT_SANDBOX_IMAGE)
            self.assertEqual(cfg.sandbox_backend, "")
            self.assertEqual(cfg.runtime_image, "")
            self.assertTrue(any("sandbox_mode" in n for n in cfg.notes))

            # Explicit CLI/env overrides still work for local dev.
            cfg_override = load_config(repo, overrides={"sandbox_mode": "off"})
            self.assertEqual(cfg_override.sandbox_mode, "off")

    def test_pipeline_ignores_cfg_runtime_image_when_base_has_none(self):
        llm = DryRunLLM(scripted=["# NO_CANDIDATE"])
        captured = {}

        def fake_plan(mode, preferred, image, runtime_image=""):
            captured["runtime_image"] = runtime_image
            return S.SandboxPlan(backend="none", mode=mode)

        with FixtureRepo() as repo:
            old_env = os.environ.pop("JITTEST_RUNTIME_IMAGE", None)
            try:
                with mock.patch.object(PL, "sandbox_plan", side_effect=fake_plan):
                    PL.run(
                        repo.path,
                        repo.base,
                        repo.head,
                        Config(risk_threshold=0.0, sandbox_mode="off", runtime_image=PIN_B),
                        llm,
                    )
            finally:
                if old_env is not None:
                    os.environ["JITTEST_RUNTIME_IMAGE"] = old_env
        self.assertEqual(captured["runtime_image"], "")

    def test_pipeline_breaks_outer_loop_on_budget_and_assessor_terminal_errors(self):
        # 1. BudgetExceeded stops outer target loop across multiple targets.
        class TwoTargetBudgetLLM(DryRunLLM):
            def __init__(self):
                super().__init__()
                self.n = 0

            def complete(self, system, user, n=1, temperature=None):
                self.n += 1
                raise BudgetExceeded("cap reached")

        with FixtureRepo() as repo:
            # Add a second changed function in head so ranked has >= 2 targets.
            calc = repo.path / "calc.py"
            calc.write_text(
                calc.read_text(encoding="utf-8") + "\ndef extra(x):\n    return x + 2\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo.path), "add", "calc.py"], check=True)
            subprocess.run(
                ["git", "-C", str(repo.path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "add extra"],
                check=True,
            )
            head2 = subprocess.run(
                ["git", "-C", str(repo.path), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            llm = TwoTargetBudgetLLM()
            PL.run(
                repo.path, repo.base, head2,
                Config(risk_threshold=0.0, max_targets=5, candidates_per_target=2, sandbox_mode="off"),
                llm,
            )
            self.assertEqual(llm.n, 1)

            # 2. Terminal assessor error stops outer loop and counts attempts.
            for exc_cls, status in (
                (ModelUnavailableError, "model_unavailable"),
                (QuotaExhaustedError, "quota_exhausted"),
            ):
                with self.subTest(status=status):
                    gen = DryRunLLM(scripted=[CATCHING_TEST])
                    with mock.patch.object(gen, "complete_json", side_effect=exc_cls("gone")) as cj:
                        rep = PL.run(
                            repo.path, repo.base, head2,
                            Config(risk_threshold=0.0, max_targets=5, candidates_per_target=1, sandbox_mode="off"),
                            gen,
                        )
                    self.assertEqual(cj.call_count, 1)
                    self.assertEqual(rep.diff_status, status)
                    self.assertGreaterEqual(rep.model_request_attempts, 2)


class TestSandboxAndGitEnvHardening(unittest.TestCase):
    def test_container_paths_and_pythonpath_respect_separator_boundary(self):
        wt = Path("/tmp/wt")
        argv = [
            "python",
            str(Path("/tmp/wt/test_a.py")),
            str(Path("/tmp/wt2/x.py")),
            f"--junitxml={Path('/tmp/wt/r.xml')}",
            f"--junitxml={Path('/tmp/wt2/x.xml')}",
        ]
        out = S._container_paths(argv, wt)
        self.assertEqual(out[1], "/workspace/test_a.py")
        self.assertEqual(out[2], str(Path("/tmp/wt2/x.py")))
        self.assertEqual(out[3], "--junitxml=/workspace/r.xml")
        self.assertEqual(out[4], f"--junitxml={Path('/tmp/wt2/x.xml')}")

        pp = os.pathsep.join([str(Path("/tmp/wt/src")), str(Path("/tmp/wt2/x.py"))])
        self.assertEqual(S._container_pythonpath(pp, wt), ["/workspace/src"])

    def test_probe_argv_hardened_and_missing_image_fails_loudly(self):
        argv = S._probe_argv("docker", S.DEFAULT_IMAGE)
        for flag in ("--pull=never", "--read-only", "--cap-drop", "ALL", "no-new-privileges", "--memory", "256m", "--pids-limit", "64"):
            self.assertIn(flag, argv)
        with mock.patch.object(S, "_image_present", return_value=False), mock.patch("subprocess.run") as sub:
            ok, detail = S.probe_backend("docker", PIN_A)
        self.assertFalse(ok)
        self.assertIn("docker pull", detail)
        sub.assert_not_called()

    def test_container_env_allowlist_and_tmpfs_nodev(self):
        self.assertTrue(S._is_allowed_container_env("JITTEST_CHILD"))
        self.assertTrue(S._is_allowed_container_env("JITTEST_INSIDE_SANDBOX"))
        for secret_var in ("JITTEST_API_KEY", "JITTEST_GITHUB_TOKEN", "JITTEST_SIGNING_KEY_PATH", "JITTEST_UNKNOWN_SECRET"):
            self.assertFalse(S._is_allowed_container_env(secret_var), secret_var)
        argv, _ = S.wrap(
            ["python", "/wd/t.py"],
            Path("/wd"),
            {"JITTEST_CHILD": "1", "JITTEST_API_KEY": "secret"},
            S.SandboxPlan(backend="docker"),
        )
        self.assertIn("/tmp:rw,exec,nosuid,nodev,size=512m", argv)
        self.assertNotIn("JITTEST_API_KEY=secret", argv)

    def test_git_env_passed_in_sandbox_and_env_readers(self):
        fake = mock.MagicMock(returncode=1, stdout="")
        with mock.patch.object(S.subprocess, "run", return_value=fake) as sub:
            S.load_runtime_image(Path("."), "HEAD")
        self.assertIn("env", sub.call_args.kwargs)
        self.assertIsInstance(sub.call_args.kwargs["env"], dict)

        fake_ok = mock.MagicMock(returncode=0, stdout="1767225600\n")
        with mock.patch("jittest.env.subprocess.run", return_value=fake_ok) as sub:
            self.assertEqual(get_commit_cutoff(Path("."), "abc"), "2026-01-01T00:00:00Z")
        self.assertIn("env", sub.call_args.kwargs)
        self.assertEqual(sub.call_args.kwargs.get("timeout"), 60)

        fake_bad = mock.MagicMock(returncode=0, stdout="not-an-epoch\n")
        with mock.patch("jittest.env.subprocess.run", return_value=fake_bad):
            self.assertEqual(get_commit_cutoff(Path("."), "abc"), "")

    def test_get_commit_cutoff_normalizes_timezone_offset_to_utc(self):
        with FixtureRepo() as repo:
            (repo.path / "tz.txt").write_text("tz\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo.path), "add", "tz.txt"], check=True)
            commit_env = dict(os.environ)
            commit_env["GIT_AUTHOR_DATE"] = "2026-06-01T17:30:00+05:30"
            commit_env["GIT_COMMITTER_DATE"] = "2026-06-01T17:30:00+05:30"
            subprocess.run(
                ["git", "-C", str(repo.path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "tz"],
                check=True,
                env=commit_env,
            )
            sha = subprocess.run(
                ["git", "-C", str(repo.path), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(get_commit_cutoff(repo.path, sha), "2026-06-01T12:00:00Z")

    def test_pipeline_preserves_terminal_status_over_rate_limited(self):
        for exc_cls, expected in (
            (QuotaExhaustedError, "quota_exhausted"),
            (ModelUnavailableError, "model_unavailable"),
        ):
            class MixedLLM(DryRunLLM):
                def __init__(self, exc_type):
                    super().__init__()
                    self._exc_type = exc_type
                    self._n = 0

                def complete(self, system: str, user: str, n: int = 1, temperature: float | None = None) -> list[str]:
                    self._n += 1
                    if self._n == 1:
                        raise RateLimitedError("429")
                    raise self._exc_type("gone")

            with FixtureRepo() as repo:
                rep = PL.run(
                    repo.path, repo.base, repo.head,
                    Config(risk_threshold=0.0, sandbox_mode="off", candidates_per_target=2),
                    MixedLLM(exc_cls),
                )
            self.assertEqual(rep.model_requests, 0)
            self.assertGreater(rep.rate_limited_candidates, 0)
            self.assertEqual(rep.diff_status, expected)

    def test_pipeline_promotes_all_timed_out_run_to_timed_out(self):
        class TimeoutLLM(DryRunLLM):
            def complete(self, system: str, user: str, n: int = 1, temperature: float | None = None) -> list[str]:
                raise TimedOutError("read timeout")

        with FixtureRepo() as repo:
            rep = PL.run(
                repo.path, repo.base, repo.head,
                Config(risk_threshold=0.0, sandbox_mode="off", candidates_per_target=2),
                TimeoutLLM(),
            )
        self.assertEqual(rep.model_requests, 0)
        self.assertEqual(rep.discarded.get("timed_out"), 2)
        self.assertEqual(rep.diff_status, "timed_out")

    def test_probe_backend_docker_timeout_is_20s(self):
        ok_proc = mock.MagicMock(returncode=0, stdout="jittest-sandbox-ok\n", stderr="")
        with mock.patch.object(S, "_image_present", return_value=True), \
             mock.patch.object(S.subprocess, "run", return_value=ok_proc) as sub:
            ok, detail = S.probe_backend("docker", PIN_A)
        self.assertTrue(ok)
        self.assertEqual(detail, "")
        self.assertEqual(sub.call_args.kwargs.get("timeout"), 20)

    def test_container_paths_reject_traversal_and_handle_mixed_slashes(self):
        wt = Path("/tmp/wt")
        argv = [
            "python",
            "/tmp/wt/test_a.py",
            "/tmp/wt/../wt2/x.py",
            "\\tmp\\wt\\sub\\test_b.py",
            "--junitxml=/tmp/wt/../wt2/r.xml",
        ]
        out = S._container_paths(argv, wt)
        self.assertEqual(out[1], "/workspace/test_a.py")
        self.assertEqual(out[2], "/tmp/wt/../wt2/x.py")
        self.assertEqual(out[3], "/workspace/sub/test_b.py")
        self.assertEqual(out[4], "--junitxml=/tmp/wt/../wt2/r.xml")

    def test_pipeline_merge_base_timeout_returns_git_failed(self):
        with FixtureRepo() as repo:
            (repo.path / "README.md").write_text("docs only\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo.path), "add", "README.md"], check=True)
            subprocess.run(
                ["git", "-C", str(repo.path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "docs"],
                check=True,
            )
            docs_head = subprocess.run(
                ["git", "-C", str(repo.path), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and "merge-base" in cmd:
                    raise subprocess.TimeoutExpired(cmd, 60)
                return real_run(cmd, *args, **kwargs)

            with mock.patch("subprocess.run", side_effect=fake_run):
                rep = PL.run(repo.path, repo.head, docs_head, Config(risk_threshold=0.0, sandbox_mode="off"), DryRunLLM())
            self.assertEqual(rep.diff_status, "git_failed")
            self.assertTrue(any("merge-base" in e for e in rep.errors))


class TestChangelogExtractor(unittest.TestCase):
    def test_extracts_only_requested_version(self):
        sample = (
            "# Changelog\n\n"
            "## Unreleased\n\n- secret wip\n\n"
            "## 0.4.2 - 2026-12-23\n\n- p0 fix\n\n"
            "## 0.4.1 - 2026-09-13\n\n- old release\n"
        )
        out = extract_section(sample, "refs/tags/v0.4.2")
        self.assertEqual(out, "## 0.4.2 - 2026-12-23\n\n- p0 fix\n")
        self.assertNotIn("Unreleased", out)
        self.assertNotIn("0.4.1", out)

        with self.assertRaises(ValueError):
            extract_section(sample, "v0.4.0")
        with self.assertRaises(ValueError):
            extract_section("## 0.4.2\na\n## 0.4.2\nb\n", "0.4.2")

        final = (
            "## [0.1.0] - 2026-07-25\n\n- scaffold\n\n"
            "All notable changes to this project are documented here.\n"
            "Format: Keep a Changelog.\n"
        )
        self.assertEqual(extract_section(final, "v0.1.0"), "## [0.1.0] - 2026-07-25\n\n- scaffold\n")


if __name__ == "__main__":
    unittest.main()
