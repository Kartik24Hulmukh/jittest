"""Component A2 production-hardening regression tests for v0.4.3."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, suppress
from pathlib import Path
from unittest import mock

from eval import false_positives as FP
from jittest import action, cli, oracles, proc, receipt
from jittest import sandbox as S
from jittest.config import load_config
from jittest.llm import HTTPLLM

from .helpers import FixtureRepo


class TestOraclesBOMHandling(unittest.TestCase):
    def test_scan_source_and_paths_handle_utf8_bom(self):
        src = "\ufeffdef test_alpha():\n    # — unicode comment\n    assert 1 == 1\n"
        res = oracles.scan_source(src, "test_bom.py")
        self.assertEqual(res.parse_error, "")
        self.assertEqual(len(res.tests), 1)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test_bom.py"
            p.write_bytes(src.encode("utf-8"))
            rep = oracles.scan_paths(tmp, ["test_bom.py"])
            self.assertEqual(rep.files[0].parse_error, "")
            self.assertEqual(len(rep.files[0].tests), 1)

    def test_scan_changed_handles_utf8_bom_and_unicode(self):
        with FixtureRepo() as repo:
            tfile = repo.path / "test_bom_changed.py"
            tfile.write_bytes(
                "\ufeffdef test_utf8_emdash():\n    assert '—' == '—'\n".encode()
            )
            subprocess.run(["git", "-C", str(repo.path), "add", "test_bom_changed.py"], check=True)
            subprocess.run(
                ["git", "-C", str(repo.path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "bom"],
                check=True,
            )
            new_head = subprocess.run(
                ["git", "-C", str(repo.path), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            rep = oracles.scan_changed(repo.path, repo.head, new_head)
            self.assertEqual(len(rep.files), 1)
            self.assertEqual(rep.files[0].parse_error, "")
            self.assertEqual(len(rep.files[0].tests), 1)


class TestDoctorInvalidApiBaseExitCode(unittest.TestCase):
    def test_doctor_returns_nonzero_on_invalid_api_base_inside_git_repo(self):
        with FixtureRepo() as repo:
            cfg = load_config(repo.path)
            with (
                mock.patch("jittest.cli.load_config", return_value=cfg),
                mock.patch.dict(os.environ, {"JITTEST_API_BASE": "http://remote.example.com/v1"}, clear=False),
                mock.patch("jittest.sandbox.detect_backend", return_value="none"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli._cmd_doctor(type("Args", (), {"repo": str(repo.path)})())
            self.assertEqual(rc, 1)
            self.assertIn("  [FAIL] model API base invalid - ", buf.getvalue())


class TestReceiptNonFiniteAndBlankReason(unittest.TestCase):
    def test_sign_and_verify_reject_nan_and_infinity(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "ed25519.pem"
            for bad_val in (float("nan"), float("inf"), float("-inf")):
                with self.subTest(bad_val=bad_val), self.assertRaises(ValueError):
                    receipt.sign_evidence({"schema_version": 1, "score": bad_val}, key_path=key)

            signed = receipt.sign_evidence({"schema_version": 1, "score": 1.0}, key_path=key)
            signed["score"] = float("nan")
            res_dict = receipt.verify_receipt(signed)
            self.assertFalse(res_dict.valid)
            self.assertEqual(res_dict.schema_status, "INVALID")
            self.assertTrue(res_dict.reason)

            raw_nan = '{"schema_version": 1, "score": NaN, "signature": {}}'
            res_str = receipt.verify_receipt(raw_nan)
            self.assertFalse(res_str.valid)
            self.assertEqual(res_str.schema_status, "INVALID")
            self.assertIn("non-finite", res_str.reason)

            f = Path(tmp) / "nan.json"
            f.write_text('{"schema_version": 1, "score": Infinity}', encoding="utf-8")
            res_file = receipt.verify_receipt(f)
            self.assertFalse(res_file.valid)
            self.assertEqual(res_file.schema_status, "INVALID")
            self.assertIn("non-finite", res_file.reason)

    def test_verify_receipt_never_returns_blank_signature_error_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "ed25519.pem"
            signed = receipt.sign_evidence({"schema_version": 1, "x": 1}, key_path=key, backend=receipt.CRYPTOGRAPHY)
            signed["x"] = 2
            res = receipt.verify_receipt(signed, backend=receipt.CRYPTOGRAPHY)
            self.assertFalse(res.valid)
            self.assertEqual(res.schema_status, "INVALID")
            self.assertTrue(res.reason.startswith("signature_verification_failed: "))
            self.assertGreater(len(res.reason), len("signature_verification_failed: "))


class TestActionNullRepoGuard(unittest.TestCase):
    def test_get_trust_context_handles_null_head_or_base_repo(self):
        payloads = [
            {"pull_request": {"head": {"repo": None}, "base": {"repo": {"full_name": "org/repo"}}}},
            {"pull_request": {"head": None, "base": {"repo": None}}},
            {"pull_request": {"head": {"repo": {"full_name": "org/repo"}}, "base": None}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for idx, payload in enumerate(payloads):
                ep = Path(tmp) / f"event_{idx}.json"
                ep.write_text(json.dumps(payload), encoding="utf-8")
                with (
                    mock.patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(ep), "GITHUB_EVENT_NAME": "pull_request"}, clear=False),
                    self.assertNoLogs(action.logger, level="WARNING"),
                ):
                    self.assertEqual(action.get_trust_context(), "unknown")


class TestLLMTokensFallback(unittest.TestCase):
    def test_total_tokens_less_than_prompt_tokens_falls_back_to_completion_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = HTTPLLM(
                model="openai/gpt-4o-mini",
                api_key="test-key",
                cache_path=Path(tmp) / "cache.sqlite",
            )
            try:
                fake_body = {
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 100, "total_tokens": 50, "completion_tokens": 25},
                }
                with mock.patch.object(client, "_post", return_value=fake_body):
                    out = client.complete("sys", "user", n=1)
                self.assertEqual(out, ["ok"])
                self.assertEqual(client.usage.input_tokens, 100)
                self.assertEqual(client.usage.output_tokens, 25)
            finally:
                if client.cache.conn is not None:
                    client.cache.conn.close()


class TestSandboxAndProcHardening(unittest.TestCase):
    def test_probe_backend_docker_timeout_is_20s(self):
        ok_proc = mock.MagicMock(returncode=0, stdout="jittest-sandbox-ok\n", stderr="")
        with (
            mock.patch.object(S, "_image_present", return_value=True),
            mock.patch.object(S.subprocess, "run", return_value=ok_proc) as sub,
        ):
            ok, detail = S.probe_backend("docker", "ghcr.io/example/img@sha256:" + "a" * 64)
        self.assertTrue(ok)
        self.assertEqual(detail, "")
        self.assertEqual(sub.call_args.kwargs.get("timeout"), 20)

    def test_unknown_sandbox_mode_logs_warning(self):
        with (
            mock.patch.object(S, "detect_backend", return_value="none"),
            self.assertLogs(S.logger, level="WARNING") as cm,
        ):
            p = S.plan("requird", probe=False)
        self.assertEqual(p.mode, "auto")
        self.assertTrue(any("requird" in msg for msg in cm.output))

    def test_false_positives_classifies_timed_out(self):
        self.assertEqual(
            FP.classify_unmeasured({"model_requests": 0, "diff_status": "timed_out"}),
            "timed_out",
        )

    def test_proc_capture_checks_sys_platform_win32(self):
        fake_stream = mock.MagicMock()
        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.object(proc.os, "pipe", side_effect=AssertionError("should not pipe on win32")),
        ):
            cap = proc._Capture(fake_stream)
        self.assertIsNone(cap.stop_pipe)

    def test_verify_redacts_abs_test_selector_and_journal_phases(self):
        from jittest import verify as V

        home = Path.home().resolve()
        abs_test = home / "fake_proj" / "test_leak.py"
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "rec.json"
            fake_home_str = str(home)
            with suppress(Exception):
                V.verify_test(
                    Path(tmp),
                    "HEAD",
                    "HEAD",
                    str(abs_test),
                    output_path=out_path,
                    sandbox_mode="off",
                )
            census_dir = Path(tmp) / "census"
            journals = list(census_dir.rglob("journal.jsonl"))
            self.assertTrue(journals, "expected census journal.jsonl")
            blob = "\n".join(j.read_text(encoding="utf-8") for j in journals)
            self.assertNotIn(fake_home_str, blob)
            self.assertIn("<USER_DIR>", blob)
            # Also verify _verify_test passes redacted_phases into finish_candidate
            v_src = Path(V.__file__).read_text(encoding="utf-8")
            self.assertIn("phases=redacted_phases", v_src)
            self.assertNotIn("phases=phase_records", v_src)


if __name__ == "__main__":
    unittest.main()
