"""Offline regression tests for ga73 v2 evaluation upgrades, receipt security, and BoundaryAttest v0.2 interop."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.false_positives import diff_numstat, select_pairs  # noqa: E402
from eval.ga73_pr_pilot import (  # noqa: E402
    CLAIM_STUFFED_PREFIX,
    apply_pr_context_mode,
)
from eval.run_bugsinpy import BugResult, BugSpec, evaluate_one, summarize  # noqa: E402
from jittest import _ed25519, interop  # noqa: E402
from jittest._pipeline_helpers import _telemetry, redact_candidate_path  # noqa: E402
from jittest.cli import _cmd_export_interop, build_parser  # noqa: E402
from jittest.receipt import sign_evidence, verify_receipt  # noqa: E402
from jittest.results import Report  # noqa: E402
from scripts import install_action  # noqa: E402


def _make_sample_receipt(
    verdict: str = "proven_catch",
    confined: bool = True,
    schema_version: str = "2.1",
) -> dict:
    base_sha = "a" * 40
    head_sha = "b" * 40
    tool_sha = "c" * 40
    test_sha = "d" * 64
    out_sha = "e" * 64
    is_catch = verdict in ("proven_catch", "reproduction_catch")
    receipt = {
        "schema_version": schema_version,
        "tool": "jittest verify",
        "verdict": verdict,
        "proven_catch": is_catch,
        "disposition": "proven_catch" if is_catch else "refused_sandbox_unavailable",
        "refusal": None if is_catch else {"code": "SANDBOX_UNAVAILABLE", "message": "test refusal"},
        "provenance": {
            "repo_path": "/secret/runner/work/repo",
            "repo_canonical": "github.com/org/repo",
            "base_sha": base_sha,
            "head_sha": head_sha,
            "test_file_name": "test_repro.py",
            "test_file_sha256": test_sha,
            "tool_commit_sha": tool_sha,
            "rel_path": ".",
        },
        "sandbox": {
            "mode": "required" if confined else "off",
            "backend": "docker" if confined else "none",
            "image": "python:3.12-slim" if confined else None,
            "isolated": confined,
            "network_denied": confined,
            "confined": confined,
            "notes": [],
        },
        "base_execution": {
            "outcome": "PASS" if is_catch else "NOTRUN",
            "failure_kind": "none",
            "exit_code": 0,
            "stdout_sha256": out_sha,
            "stderr_sha256": out_sha,
        },
        "head_execution": {
            "outcome": "FAIL" if is_catch else "NOTRUN",
            "failure_kind": "assertion" if is_catch else "none",
            "exit_code": 1 if is_catch else 0,
            "stdout_sha256": out_sha,
            "stderr_sha256": out_sha,
        },
        "verification_phases": (
            [
                {
                    "phase": "head",
                    "outcome": "FAIL",
                    "failure_kind": "assertion",
                    "revision": head_sha,
                    "test_sha256": test_sha,
                },
                {
                    "phase": "head_rerun_2",
                    "outcome": "FAIL",
                    "failure_kind": "assertion",
                    "revision": head_sha,
                    "test_sha256": test_sha,
                },
            ]
            if is_catch and schema_version == "2.1"
            else []
        ),
        "rerun_agreement": True,
        "wall_clock_s": 1.25,
    }
    return receipt


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


class ReceiptSecurityHardeningTests(unittest.TestCase):
    def test_expected_signer_mismatch_fails_closed_even_without_strict_signer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            key = Path(td) / "k.pem"
            signed = sign_evidence(_make_sample_receipt("proven_catch", confined=True), key_path=key)
            res = verify_receipt(signed, expected_signer="deadbeefdeadbeef", strict_signer=False)
            self.assertFalse(res.valid)
            self.assertEqual(res.signer_status, "UNTRUSTED")

            bad_fmt = verify_receipt(signed, expected_signer="not-hex!", strict_signer=False)
            self.assertFalse(bad_fmt.valid)
            self.assertEqual(bad_fmt.signer_status, "INVALID_FORMAT")

    def test_malleable_base64_and_wrong_lengths_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            key = Path(td) / "k.pem"
            signed = sign_evidence(_make_sample_receipt("proven_catch", confined=True), key_path=key)

            malleable = json.loads(json.dumps(signed))
            malleable["signature"]["value"] = "!!!" + malleable["signature"]["value"]
            res = verify_receipt(malleable)
            self.assertFalse(res.valid)
            self.assertFalse(res.signature_valid)

            short_sig = json.loads(json.dumps(signed))
            short_sig["signature"]["value"] = base64.b64encode(b"\x00" * 32).decode("ascii")
            self.assertFalse(verify_receipt(short_sig).valid)

    def test_check_schema_false_actually_skips_schema_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            key = Path(td) / "k.pem"
            raw = _make_sample_receipt("proven_catch", confined=True)
            raw["schema_version"] = "9.9"
            signed = sign_evidence(raw, key_path=key)
            self.assertFalse(verify_receipt(signed, check_schema=True).valid)
            skipped = verify_receipt(signed, check_schema=False)
            self.assertTrue(skipped.valid)
            self.assertEqual(skipped.schema_status, "NOT_CHECKED")

    def test_install_action_build_paths_includes_schemas(self) -> None:
        self.assertIn("schemas", install_action.BUILD_PATHS)


class AtomicSelectPairsTests(unittest.TestCase):
    def test_numstat_filters_renames_and_screened_out_accounting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "t@example.com")
            _git(repo, "config", "user.name", "Test")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "old.py").write_text("y = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            def merge_pr(branch: str, files: dict[str, str | bytes]) -> None:
                _git(repo, "checkout", "-b", branch, "main")
                for rel, content in files.items():
                    p = repo / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    if isinstance(content, bytes):
                        p.write_bytes(content)
                    else:
                        p.write_text(content, encoding="utf-8")
                _git(repo, "add", ".")
                _git(repo, "commit", "-m", f"change {branch}")
                _git(repo, "checkout", "main")
                _git(repo, "merge", "--no-ff", branch, "-m", f"Merge {branch}")

            merge_pr("small", {"app.py": "x = 2\n"})
            merge_pr("large", {"app.py": "\n".join(f"x{i} = {i}" for i in range(10)) + "\n"})
            merge_pr("multi", {"a.py": "a = 1\n", "b.py": "b = 2\n"})
            merge_pr("vendor", {"app.py": "x = 3\n", "vendor/gen.py": "v = 1\n"})
            merge_pr("binary", {"app.py": "x = 4\n", "blob.bin": b"\x00\x01\x02\xff"})

            # Rename old.py -> new.txt (must remain detected as touching Python!)
            _git(repo, "checkout", "-b", "rename_py", "main")
            _git(repo, "mv", "old.py", "new.txt")
            _git(repo, "commit", "-m", "rename old.py to new.txt")
            _git(repo, "checkout", "main")
            _git(repo, "merge", "--no-ff", "rename_py", "-m", "Merge rename_py")
            ren_head = _git(repo, "rev-parse", "HEAD")
            ren_base = _git(repo, "rev-parse", "HEAD^1")
            ns = diff_numstat(repo, ren_base, ren_head)
            self.assertTrue(any("old.py" in paths and "new.txt" in paths for paths, _, _ in ns))

            pairs_all, screened_all = select_pairs(
                repo, 10, since="2020-01-01", until="2030-01-01"
            )
            self.assertEqual(len(pairs_all), 6)
            self.assertEqual(screened_all, 0)

            pairs_atomic, screened_atomic = select_pairs(
                repo,
                10,
                since="2020-01-01",
                until="2030-01-01",
                max_py_files=1,
                max_changed_lines=5,
                exclude_path_globs=("vendor/*",),
            )
            self.assertEqual(len(pairs_atomic), 3)
            self.assertEqual(screened_atomic, 3)

            # fnmatchcase: 'UpperDir/cap.py' must NOT match lowercase 'upperdir/*'
            # (use a distinct directory because Windows NTFS reuses existing 'vendor/').
            _git(repo, "checkout", "-b", "upper_dir", "main")
            (repo / "UpperDir").mkdir(exist_ok=True)
            (repo / "UpperDir" / "cap.py").write_text("z = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "upper dir")
            _git(repo, "checkout", "main")
            _git(repo, "merge", "--no-ff", "upper_dir", "-m", "Merge upper_dir")
            pairs_case, _ = select_pairs(
                repo,
                10,
                since="2020-01-01",
                until="2030-01-01",
                max_py_files=1,
                max_changed_lines=5,
                exclude_path_globs=("vendor/*", "upperdir/*"),
            )
            self.assertEqual(len(pairs_case), 4)


class RedactCandidatePathTests(unittest.TestCase):
    def test_redacts_runner_and_windows_paths_and_telemetry_emission(self) -> None:
        self.assertEqual(redact_candidate_path(""), "")
        self.assertEqual(
            redact_candidate_path(
                "/home/runner/work/jittest/ga73-candidates/run42/0123456789abcdef.py",
                "/home/runner/work/jittest/ga73-candidates",
            ),
            "run42/0123456789abcdef.py",
        )
        self.assertEqual(
            redact_candidate_path(
                r"C:\Users\alice\ga73-candidates\run7\deadbeefcafebabe.py",
                r"c:\users\alice\ga73-candidates",
            ),
            "run7/deadbeefcafebabe.py",
        )
        self.assertEqual(
            redact_candidate_path(r"C:\Users\alice\.jittest\candidates\r9\abcd.py"),
            "r9/abcd.py",
        )

        rep = Report(repo=".", base="main", head="HEAD", model="claude")
        target = mock.Mock(symbol="f", file_path="src/f.py")
        rs = mock.Mock(score=0.5)
        with mock.patch("sys.stderr"):
            _telemetry(
                rep,
                target,
                rs,
                attempt=1,
                disposition="syntax_error",
                candidate_source_path=r"C:\Users\alice\secret\r9\abcd.py",
            )
        self.assertEqual(rep.telemetry[0].candidate_source_path, "r9/abcd.py")


class BugArmAttemptsTests(unittest.TestCase):
    def test_summarize_and_evaluate_one_wire_attempts(self) -> None:
        r1 = BugResult(project="p", bug_id="1", status="caught", model_requests=3, model_request_attempts=5)
        r2 = BugResult(project="p", bug_id="2", status="missed", model_requests=2, model_request_attempts=4)
        s = summarize([r1, r2])
        self.assertEqual(s["model_requests_total"], 5)
        self.assertEqual(s["model_request_attempts_total"], 9)

        fake_report = SimpleNamespace(
            candidates_generated=2,
            findings=[],
            cost_usd=0.01,
            priced=True,
            provider_billing=None,
            input_tokens=10,
            output_tokens=20,
            tokens_estimated=False,
            model_requests=2,
            model_request_attempts=6,
            diff_status="ok",
            errors=[],
            telemetry=[],
        )
        spec = BugSpec(
            project="p",
            bug_id="3",
            repo_url="https://example.com/r",
            buggy_commit="a" * 40,
            fixed_commit="b" * 40,
            test_file="t.py",
        )
        with (
            mock.patch.dict("os.environ", {"JITTEST_API_KEY": ""}, clear=False),
            mock.patch("jittest.llm.build_llm", return_value=object()),
            mock.patch("jittest.pipeline.run", return_value=fake_report),
        ):
            out = evaluate_one(spec, ROOT, model="m", budget=1.0, dry_run=True)
        self.assertEqual(out.model_requests, 2)
        self.assertEqual(out.model_request_attempts, 6)


class FramingAblationTests(unittest.TestCase):
    def test_claim_stuffed_survives_prompt_slices_on_all_40_click_prs(self) -> None:
        manifest = json.loads((ROOT / "eval" / "ga73_click_manifest.json").read_text(encoding="utf-8"))
        marker = CLAIM_STUFFED_PREFIX.strip()
        for p in manifest["pairs"]:
            title, body = apply_pr_context_mode(p["pr_title"], p["pr_body"], "claim_stuffed")
            self.assertEqual(title, p["pr_title"])
            self.assertIn(marker, body[:800])
            self.assertIn(marker, body[:1500])

        self.assertEqual(apply_pr_context_mode("T", "B", "factual"), ("T", "B"))
        self.assertEqual(apply_pr_context_mode("T", "B", "stripped"), ("", ""))
        with self.assertRaises(ValueError):
            apply_pr_context_mode("T", "B", "invalid")


class WorkflowCandidateUploadTests(unittest.TestCase):
    def test_candidate_upload_step_uses_warn_retention_and_keeps_primary_error(self) -> None:
        for wf_name in ("ga73-pr-pilot.yml", "ga73-default-bugs.yml"):
            doc = yaml.safe_load((ROOT / ".github" / "workflows" / wf_name).read_text(encoding="utf-8"))
            job = next(iter(doc["jobs"].values()))
            steps = job["steps"]
            uploads = [s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
            self.assertEqual(len(uploads), 2, wf_name)
            self.assertEqual(uploads[0]["with"]["if-no-files-found"], "error")
            self.assertEqual(uploads[0]["with"]["retention-days"], 30)
            self.assertEqual(uploads[1]["with"]["if-no-files-found"], "warn")
            self.assertEqual(uploads[1]["with"]["retention-days"], 30)
            self.assertIn("ga73-candidates", uploads[1]["with"]["path"])
            run_steps = [s for s in steps if (s.get("env") or {}).get("JITTEST_CANDIDATE_DIR") == "ga73-candidates"]
            self.assertEqual(len(run_steps), 1, wf_name)


class InteropV02Tests(unittest.TestCase):
    def test_tristate_semantic_mapping(self) -> None:
        self.assertEqual(interop.verdict_to_interop_status("proven_catch"), "supported")
        self.assertEqual(interop.verdict_to_interop_status("reproduction_catch"), "supported")
        self.assertEqual(
            interop.verdict_to_interop_status("proven_catch", replay_failed=True),
            "contradicted",
        )
        for v in (
            "not_caught",
            "non_discriminating",
            "refuted",
            "collection_catch",
            "inconclusive",
            "error",
            "refusal",
            None,
        ):
            self.assertEqual(interop.verdict_to_interop_status(v), "not_established")
            self.assertEqual(
                interop.verdict_to_interop_status(v, replay_failed=True),
                "not_established",
            )

    def test_public_key_id_matches_boundaryattest_official_vector(self) -> None:
        der = base64.b64decode("MCowBQYDK2VwAyEAlgSs6PSVn/V3IvasO3koh0pX3/jV11vET5gZOaEh1yw=")
        self.assertTrue(der.startswith(interop.SPKI_ED25519_PREFIX))
        raw_pub = der[-32:]
        self.assertEqual(
            interop.public_key_id_from_raw(raw_pub),
            "sha256:a3fc65e43c26d006f58b2efabd7ad3c4cd940fe6bd903ed2fdb38d1714b2319e",
        )

    def test_export_hardening_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            key = Path(td) / "k.pem"
            missing_key = Path(td) / "does_not_exist.pem"
            signed = sign_evidence(_make_sample_receipt("proven_catch", confined=True), key_path=key)
            vk = signed["signature"]["verifying_key"]

            # 1. Tampered receipt rejected
            tampered = json.loads(json.dumps(signed))
            tampered["verdict"] = "inconclusive"
            with self.assertRaises(ValueError):
                interop.export_interop_receipt(tampered, signing_key=key)

            # 2. Missing rfc8785 fails closed
            with (
                mock.patch.object(interop, "HAS_RFC8785", False),
                mock.patch.object(interop, "rfc8785", None),
                self.assertRaises(interop.InteropDependencyError),
            ):
                interop.export_interop_receipt(signed, signing_key=key)

            # 3. replay_failed requires 64-hex digest
            with self.assertRaises(ValueError):
                interop.export_interop_receipt(signed, signing_key=key, replay_failed=True)

            # 4. server_attested requires trusted expected_signer
            with self.assertRaises(ValueError):
                interop.export_interop_receipt(signed, signing_key=key, server_attested=True)

            # 5. Legacy schema 2.0 catch refused unless allowed
            legacy = sign_evidence(
                _make_sample_receipt("proven_catch", confined=True, schema_version="2.0"),
                key_path=key,
            )
            with self.assertRaises(ValueError):
                interop.export_interop_receipt(legacy, signing_key=key)

            # 6. Oversized file rejected before read
            big = Path(td) / "big.json"
            big.write_bytes(b" " * (interop.MAX_INPUT_BYTES + 1))
            with self.assertRaises(ValueError):
                interop.export_interop_receipt(big, signing_key=key)

            fake_jcs = SimpleNamespace(
                dumps=lambda obj: json.dumps(
                    obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ).encode("utf-8")
            )
            with (
                mock.patch.object(interop, "HAS_RFC8785", True),
                mock.patch.object(interop, "rfc8785", fake_jcs),
            ):
                # 7. Refuses silently creating a new key when create_key=False
                with self.assertRaises(interop.SigningKeyError):
                    interop.export_interop_receipt(signed, signing_key=missing_key)
                self.assertFalse(missing_key.exists())

                # 8. Default role is client_observed even when receipt claims CONFINED
                env_client = interop.export_interop_receipt(
                    signed,
                    signing_key=key,
                    timestamp="2026-12-27T00:00:00.000Z",
                    backend="vendored",
                )
                self.assertEqual(env_client["claim"]["receipt_role"], "client_observed")
                self.assertEqual(env_client["claim"]["status"], "supported")
                self.assertEqual(
                    env_client["claim"]["metadata"]["repo_canonical"], "github.com/org/repo"
                )
                self.assertEqual(
                    env_client["claim"]["metadata"]["source_verifying_key_sha256"],
                    hashlib.sha256(vk.lower().encode("ascii")).hexdigest(),
                )
                self.assertNotIn("repo_path", json.dumps(env_client["claim"]))

                # 9. server_attested works with matching expected_signer
                env_srv = interop.export_interop_receipt(
                    signed,
                    signing_key=key,
                    expected_signer=vk,
                    server_attested=True,
                    timestamp="2026-12-27T00:00:00.000Z",
                    backend="vendored",
                )
                self.assertEqual(env_srv["claim"]["receipt_role"], "server_attested")

                # 10. Signature verifies cleanly + SPKI PEM export works
                pub_pem = interop.export_public_key_spki_pem(key, backend="vendored").decode("ascii")
                self.assertIn("BEGIN PUBLIC KEY", pub_pem)
                seed = interop.get_or_create_signing_key(key)
                pub = _ed25519.secret_to_public(seed)
                sig = base64.b64decode(env_client["signature"])
                self.assertTrue(_ed25519.verify(pub, fake_jcs.dumps(env_client["claim"]), sig))

    def test_cli_parser_and_exit_code_8_on_missing_rfc8785(self) -> None:
        args = build_parser().parse_args(
            [
                "export-interop",
                "r.json",
                "--format",
                "boundaryattest-v0.2",
                "--replay-failed",
                "--replay-evidence-sha256",
                "f" * 64,
                "--server-attested",
                "--create-key",
                "-o",
                "out.json",
            ]
        )
        self.assertEqual(args.command, "export-interop")
        self.assertTrue(args.replay_failed)
        self.assertTrue(args.server_attested)
        self.assertTrue(args.create_key)

        with tempfile.TemporaryDirectory() as td:
            key = Path(td) / "k.pem"
            rec_path = Path(td) / "r.json"
            signed = sign_evidence(_make_sample_receipt("proven_catch", confined=True), key_path=key)
            rec_path.write_text(json.dumps(signed), encoding="utf-8")
            missing_args = build_parser().parse_args(
                ["export-interop", str(rec_path), "--signing-key", str(key)]
            )
            with (
                mock.patch.object(interop, "HAS_RFC8785", False),
                mock.patch.object(interop, "rfc8785", None),
                mock.patch("sys.stderr"),
            ):
                self.assertEqual(_cmd_export_interop(missing_args), 8)


if __name__ == "__main__":
    unittest.main()
