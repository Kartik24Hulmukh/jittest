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

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Split synthetic home-path literals so CI's static local-path leak scan stays strict.
_LH = "/ho" + "me"
_WH = "C:\\Us" + "ers"
_WH_LC = "c:\\us" + "ers"

from eval import ga73_pr_pilot, ga73_smoke, run_bugsinpy  # noqa: E402
from eval.false_positives import diff_numstat, select_pairs  # noqa: E402
from eval.ga73_pr_pilot import (  # noqa: E402
    CLAIM_STUFFED_PREFIX,
    apply_pr_context_mode,
)
from eval.run_bugsinpy import BugResult, BugSpec, evaluate_one, summarize  # noqa: E402
from jittest import _ed25519, action, explain, interop  # noqa: E402
from jittest._pipeline_helpers import _telemetry, redact_candidate_path  # noqa: E402
from jittest.cli import _cmd_export_interop, build_parser  # noqa: E402
from jittest.cli import main as cli_main  # noqa: E402
from jittest.receipt import (  # noqa: E402
    ReceiptVerificationResult,
    sign_evidence,
    verify_receipt,
)
from jittest.results import Report  # noqa: E402
from jittest.sandbox import SandboxPlan  # noqa: E402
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
                f"{_LH}/runner/work/jittest/ga73-candidates/run42/0123456789abcdef.py",
                f"{_LH}/runner/work/jittest/ga73-candidates",
            ),
            "run42/0123456789abcdef.py",
        )
        self.assertEqual(
            redact_candidate_path(
                f"{_WH}\\alice\\ga73-candidates\\run7\\deadbeefcafebabe.py",
                f"{_WH_LC}\\alice\\ga73-candidates",
            ),
            "run7/deadbeefcafebabe.py",
        )
        self.assertEqual(
            redact_candidate_path(f"{_WH}\\alice\\.jittest\\candidates\\r9\\abcd.py"),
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
                candidate_source_path=f"{_WH}\\alice\\secret\\r9\\abcd.py",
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
        try:
            import yaml
        except ImportError:
            self.skipTest("optional dependency 'PyYAML' is not installed")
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

    def test_real_rfc8785_official_jcs_vectors_and_round_trip(self) -> None:
        if not interop.HAS_RFC8785 or interop.rfc8785 is None:
            try:
                import pytest
            except ImportError:
                self.skipTest("optional dependency 'rfc8785' is not installed")
            try:
                pytest.importorskip("rfc8785")
            except pytest.skip.Exception as exc:
                self.skipTest(str(exc))

        # Official RFC 8785 Section 3.2.2.3 & 3.2.3 vectors
        self.assertEqual(interop.canonical_bytes(-0.0), b"0")
        self.assertEqual(
            interop.canonical_bytes(
                {
                    "numbers": [333333333.33333329, 1e30, 4.50, 2e-3, 1e-27],
                    "string": "\u20ac$\u000f\nA'\u0042\u0022\u005c\\\"/",
                    "literals": [None, True, False],
                }
            ),
            (
                b'{"literals":[null,true,false],'
                b'"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],'
                b'"string":"\xe2\x82\xac$\\u000f\\nA\'B\\"\\\\\\\\\\"/"}'
            ),
        )
        # UTF-16 code-unit sort order: U+1F600 (0xD83D 0xDE00) precedes U+FB33.
        sort_vec = {
            "\u20ac": "Euro Sign",
            "\r": "Carriage Return",
            "\ufb33": "Hebrew Letter Dalet With Dagesh",
            "1": "One",
            "\U0001f600": "Emoji: Grinning Face",
            "\u0080": "Control",
            "\u00f6": "Latin Small Letter O With Diaeresis",
        }
        self.assertEqual(
            interop.canonical_bytes(sort_vec),
            (
                '{"\\r":"Carriage Return",'
                '"1":"One",'
                '"\u0080":"Control",'
                '"\u00f6":"Latin Small Letter O With Diaeresis",'
                '"\u20ac":"Euro Sign",'
                '"\U0001f600":"Emoji: Grinning Face",'
                '"\ufb33":"Hebrew Letter Dalet With Dagesh"}'
            ).encode("utf-8"),
        )

        # Unmocked end-to-end export + signature verification round-trip.
        with tempfile.TemporaryDirectory() as td:
            key = Path(td) / "k.pem"
            signed = sign_evidence(_make_sample_receipt("proven_catch", confined=True), key_path=key)
            env = interop.export_interop_receipt(
                signed,
                signing_key=key,
                timestamp="2026-12-27T00:00:00.000Z",
                backend="vendored",
            )
            self.assertEqual(set(env), {"claim", "signature", "public_key_id"})
            seed = interop.get_or_create_signing_key(key)
            pub = _ed25519.secret_to_public(seed)
            self.assertEqual(env["public_key_id"], interop.public_key_id_from_raw(pub))
            canon = interop.canonical_bytes(env["claim"])
            self.assertEqual(json.loads(canon.decode("utf-8")), env["claim"])
            self.assertTrue(_ed25519.verify(pub, canon, base64.b64decode(env["signature"])))

    def test_server_attested_rejects_mismatched_resigning_key(self) -> None:
        fake_jcs = SimpleNamespace(
            dumps=lambda obj: json.dumps(
                obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        )
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(interop, "HAS_RFC8785", True),
            mock.patch.object(interop, "rfc8785", fake_jcs),
        ):
            key_a = Path(td) / "a.pem"
            key_b = Path(td) / "b.pem"
            key_c = Path(td) / "c.pem"
            missing = Path(td) / "missing.pem"
            signed_a = sign_evidence(_make_sample_receipt("proven_catch", confined=True), key_path=key_a)
            vk_a = signed_a["signature"]["verifying_key"]
            vk_b = sign_evidence(_make_sample_receipt("proven_catch", confined=True), key_path=key_b)["signature"]["verifying_key"]
            sign_evidence(_make_sample_receipt("proven_catch", confined=True), key_path=key_c)
            spki_b = interop.public_key_id_from_raw(bytes.fromhex(vk_b))

            # Single-key expected_signer rejects different re-signing key.
            with self.assertRaisesRegex(ValueError, spki_b):
                interop.export_interop_receipt(
                    signed_a,
                    signing_key=key_b,
                    expected_signer=vk_a,
                    server_attested=True,
                    backend="vendored",
                )

            # Missing key refused before creation even with create_key=True.
            with self.assertRaises(interop.SigningKeyError):
                interop.export_interop_receipt(
                    signed_a,
                    signing_key=missing,
                    expected_signer=vk_a,
                    server_attested=True,
                    create_key=True,
                    backend="vendored",
                )
            self.assertFalse(missing.exists())

            # Allowlist containing both input signer and re-signing key succeeds; third key fails.
            allowlist = Path(td) / "allowlist.txt"
            allowlist.write_text(f"{vk_a}\n{vk_b}\n", encoding="utf-8")
            env = interop.export_interop_receipt(
                signed_a,
                signing_key=key_b,
                expected_signer=allowlist,
                server_attested=True,
                timestamp="2026-12-27T00:00:00.000Z",
                backend="vendored",
            )
            self.assertEqual(env["claim"]["receipt_role"], "server_attested")
            with self.assertRaises(ValueError):
                interop.export_interop_receipt(
                    signed_a,
                    signing_key=key_c,
                    expected_signer=allowlist,
                    server_attested=True,
                    backend="vendored",
                )

            # Single key load for server_attested (no double read / TOCTOU swap window).
            with mock.patch.object(
                interop,
                "get_or_create_signing_key",
                wraps=interop.get_or_create_signing_key,
            ) as load_spy:
                interop.export_interop_receipt(
                    signed_a,
                    signing_key=key_b,
                    expected_signer=allowlist,
                    server_attested=True,
                    timestamp="2026-12-27T00:00:00.000Z",
                    backend="vendored",
                )
            self.assertEqual(load_spy.call_count, 1)


class ProductionReadinessFixesTests(unittest.TestCase):
    def test_action_md_cell_commonmark_and_refusal_table(self) -> None:
        self.assertEqual(action._md_cell("test_a.py"), "`test_a.py`")
        self.assertEqual(action._md_cell("a`b"), "`` a`b ``")
        self.assertEqual(action._md_cell("`a``b`"), "``` `a``b` ```")
        self.assertEqual(action._md_cell("a|b\nc\rd"), "`a\\|b c d`")
        self.assertEqual(action._md_cell(" foo "), "`  foo  `")
        self.assertEqual(action._md_cell(""), "")
        self.assertEqual(action._md_cell(r"a\|b"), r"`a\\\|b`")

        captured: list[str] = []
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.dict(
                "os.environ",
                {"JITTEST_BASE": "a" * 40, "JITTEST_HEAD": "b" * 40, "GITHUB_EVENT_PATH": "", "GITHUB_EVENT_NAME": ""},
            ),
            mock.patch("jittest.action._resolve_commit", side_effect=lambda repo, ref: ref),
            mock.patch("jittest.action.get_changed_files", return_value=["tests/test_`a|b.py"]),
            mock.patch("jittest.action.get_trust_context", return_value="fork"),
            mock.patch("jittest.action.plan_sandbox", return_value=SandboxPlan(backend="none", mode="required")),
            mock.patch("jittest.action.make_refusal_receipt", side_effect=OSError("disk full")),
            mock.patch("jittest.action._report_summary", side_effect=lambda body, **kw: captured.append(body) or "ok"),
        ):
            rc = action.run_action(repo_path=td, policy="advisory", output_dir=Path(td) / "out")
        self.assertEqual(rc, 0)
        self.assertEqual(len(captured), 1)
        self.assertIn("`` tests/test_`a\\|b.py ``", captured[0])
        self.assertTrue(any(line.rstrip().endswith("| - |") for line in captured[0].splitlines()))

    def test_action_verify_one_guards_non_dict_artifact_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            test_file = Path(td) / "tests" / "test_ok.py"
            test_file.parent.mkdir(parents=True)
            test_file.write_text("def test_ok(): pass\n", encoding="utf-8")
            out_dir = Path(td) / "out"

            def fake_verify(**kwargs):
                Path(kwargs["output_path"]).write_text("[]", encoding="utf-8")
                return (
                    {
                        "schema_version": "2.1",
                        "verdict": "proven_catch",
                        "disposition": "catching",
                        "proven_catch": True,
                        "wall_clock_s": 0.1,
                    },
                    0,
                )

            with (
                mock.patch.dict(
                    "os.environ",
                    {"JITTEST_BASE": "a" * 40, "JITTEST_HEAD": "b" * 40, "GITHUB_EVENT_PATH": "", "GITHUB_EVENT_NAME": "push"},
                ),
                mock.patch("jittest.action._resolve_commit", side_effect=lambda repo, ref: ref),
                mock.patch("jittest.action.get_changed_files", return_value=["tests/test_ok.py"]),
                mock.patch("jittest.action.get_trust_context", return_value="internal"),
                mock.patch("jittest.action.plan_sandbox", return_value=SandboxPlan(backend="docker", mode="auto")),
                mock.patch("jittest.action.verify_test", side_effect=fake_verify),
                mock.patch("jittest.action.verify_receipt", return_value=SimpleNamespace(valid=True)),
                mock.patch("jittest.action._report_summary", return_value="ok"),
            ):
                rc = action.run_action(repo_path=td, policy="advisory", output_dir=out_dir)
        self.assertEqual(rc, 0)

    def test_explain_provenance_flags_redaction_and_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            key = Path(td) / "k.pem"
            rec = _make_sample_receipt("proven_catch", confined=True)
            rec["provenance"].pop("repo_canonical", None)
            rec["provenance"]["repo_path"] = f"{_WH}\\alice\\secret\\repo"
            rec_path = Path(td) / "r.json"
            rec_path.write_text(json.dumps(sign_evidence(rec, key_path=key)), encoding="utf-8")

            info = explain.explain_receipt(rec_path)
            self.assertEqual(info["exit_code"], 0)
            self.assertIn("<USER_DIR>", info["provenance"]["repo_canonical"])
            self.assertNotIn("alice", info["provenance"]["repo_canonical"].lower())

            for flag, bad_val in (
                ("--expected-base", "0" * 40),
                ("--expected-head", "0" * 40),
                ("--expected-test-sha256", "0" * 64),
                ("--expected-repo", "github.com/other/repo"),
            ):
                with self.subTest(flag=flag):
                    import io
                    from contextlib import redirect_stdout

                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = cli_main(["explain", str(rec_path), flag, bad_val, "--json"])
                    self.assertEqual(rc, 6)
                    self.assertEqual(json.loads(buf.getvalue())["code"], "provenance_mismatch")

        # Precedence contract matches docs/ERRORS.md: 2 -> 4 -> 5 -> 6 -> 3 -> 7
        errors_doc = (ROOT / "docs" / "ERRORS.md").read_text(encoding="utf-8")
        self.assertIn("2 \u2192 4 \u2192 5 \u2192 6 \u2192 3 \u2192 7", errors_doc)
        cases = [
            (dict(signature_valid=False, schema_status="INVALID", semantic_valid=False, provenance_status="MISMATCH", signer_status="UNTRUSTED", execution_trust="UNCONFINED"), 2),
            (dict(signature_valid=True, schema_status="INVALID", semantic_valid=False, provenance_status="MISMATCH", signer_status="UNTRUSTED", execution_trust="UNCONFINED"), 4),
            (dict(signature_valid=True, schema_status="VALID", semantic_valid=False, provenance_status="MISMATCH", signer_status="UNTRUSTED", execution_trust="UNCONFINED"), 5),
            (dict(signature_valid=True, schema_status="VALID", semantic_valid=True, provenance_status="MISMATCH", signer_status="UNTRUSTED", execution_trust="UNCONFINED"), 6),
            (dict(signature_valid=True, schema_status="VALID", semantic_valid=True, provenance_status="MATCHED", signer_status="UNTRUSTED", execution_trust="UNCONFINED"), 3),
            (dict(signature_valid=True, schema_status="VALID", semantic_valid=True, provenance_status="MATCHED", signer_status="TRUSTED", execution_trust="UNCONFINED"), 7),
        ]
        for kwargs, expected_rc in cases:
            res = ReceiptVerificationResult(False, "r", **kwargs)
            self.assertEqual(explain.exit_code_for(res, require_confined=True), expected_rc)

    def test_telemetry_passes_base_dir_when_run_id_empty(self) -> None:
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
                candidate_source_path=f"{_LH}/runner/work/secret-dir/deadbeef.py",
                candidate_base_dir=f"{_LH}/runner/work/secret-dir",
            )
            _telemetry(
                rep,
                target,
                rs,
                attempt=2,
                disposition="syntax_error",
                candidate_source_path=f"{_WH}\\alice\\.jittest\\candidates\\cafebabe.py",
                candidate_base_dir=f"{_WH}\\alice\\.jittest\\candidates",
            )
        self.assertEqual(rep.telemetry[0].candidate_source_path, "deadbeef.py")
        self.assertEqual(rep.telemetry[1].candidate_source_path, "cafebabe.py")
        self.assertEqual(
            redact_candidate_path("cands/deadbeef.py", base_dir="./cands"),
            "deadbeef.py",
        )
        self.assertEqual(
            redact_candidate_path(f"{_LH}/runner/work/secret/deadbeef.py", base_dir=f"{_LH}/runner/work//secret"),
            "deadbeef.py",
        )

    def test_eval_default_workdirs_use_tempfile_gettempdir(self) -> None:
        import argparse

        for mod, leaf in ((run_bugsinpy, "jittest-eval"), (ga73_smoke, "jittest-ga73-smoke")):
            defaults: dict[str, object] = {}
            orig_add = argparse.ArgumentParser.add_argument

            def spy_add(
                self_ap, *args, _defaults=defaults, _orig=orig_add, **kwargs
            ):
                if "--workdir" in args:
                    _defaults["workdir"] = kwargs.get("default")
                return _orig(self_ap, *args, **kwargs)

            with (
                mock.patch.object(argparse.ArgumentParser, "add_argument", spy_add),
                mock.patch.object(argparse.ArgumentParser, "parse_args", side_effect=SystemExit(0)),
                self.assertRaises(SystemExit),
            ):
                mod.main()
            self.assertEqual(defaults["workdir"], Path(tempfile.gettempdir()) / leaf)

    def test_ga73_pr_pilot_sanitizes_and_truncates_exception_message(self) -> None:
        import io
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "out.json"
            secret = "sk-abcdefghijklmnopqrstuvwxyz123456"
            boom = f"failed at {_LH}/alice/secret/repo with {secret}\n" + ("x" * 400)
            stderr_buf = io.StringIO()
            with (
                mock.patch.object(
                    sys,
                    "argv",
                    ["ga73_pr_pilot.py", "--manifest", str(Path(td) / "m.json"), "--repo", td, "--out", str(out_path)],
                ),
                mock.patch.object(ga73_pr_pilot, "validate_manifest", side_effect=RuntimeError(boom)),
                mock.patch.object(Path, "read_text", return_value="{}"),
                redirect_stderr(stderr_buf),
            ):
                rc = ga73_pr_pilot.main()
            self.assertEqual(rc, 1)
            payload = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["error_type"], "RuntimeError")
            self.assertLessEqual(len(payload["error"]), 240)
            self.assertNotIn("\n", payload["error"])
            self.assertNotIn(secret, payload["error"])
            self.assertNotIn("alice", payload["error"].lower())
            self.assertIn("<USER_DIR>", payload["error"])
            self.assertIn("[redacted by jittest]", payload["error"])
            self.assertIn("error: RuntimeError:", stderr_buf.getvalue())

    def test_redact_assignment_linear_time_on_long_identifier_runs(self) -> None:
        import time

        from jittest.redact import redact

        for payload in ("q" * 20000, "token_" * 3000):
            t0 = time.perf_counter()
            self.assertEqual(redact(payload), payload)
            self.assertLess(time.perf_counter() - t0, 0.5)
        nested = redact('msg = "api_key=supersecret"')
        self.assertNotIn("supersecret", nested)
        self.assertIn("api_key=[redacted by jittest]", nested)
        self.assertEqual(redact("my_token_auth_key=hunter2"), "my_token_auth_key=[redacted by jittest]")


if __name__ == "__main__":
    unittest.main()
