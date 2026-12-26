"""Offline regression tests for ga73 v2 evaluation upgrades and BoundaryAttest v0.2 interop."""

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

from eval.false_positives import select_pairs  # noqa: E402
from eval.ga73_pr_pilot import (  # noqa: E402
    CLAIM_STUFFED_PREFIX,
    apply_pr_context_mode,
)
from eval.run_bugsinpy import BugResult, BugSpec, evaluate_one, summarize  # noqa: E402
from jittest import _ed25519, interop  # noqa: E402
from jittest._pipeline_helpers import redact_candidate_path  # noqa: E402
from jittest.cli import build_parser  # noqa: E402
from jittest.receipt import sign_evidence  # noqa: E402


def _make_sample_receipt(verdict: str = "proven_catch", confined: bool = True) -> dict:
    base_sha = "a" * 40
    head_sha = "b" * 40
    tool_sha = "c" * 40
    test_sha = "d" * 64
    out_sha = "e" * 64
    is_catch = verdict in ("proven_catch", "reproduction_catch")
    receipt = {
        "schema_version": "2.1",
        "tool": "jittest verify",
        "verdict": verdict,
        "proven_catch": is_catch,
        "disposition": "proven_catch" if is_catch else "refused_sandbox_unavailable",
        "refusal": None if is_catch else {"code": "SANDBOX_UNAVAILABLE", "message": "test refusal"},
        "provenance": {
            "repo_path": "/secret/runner/work/repo",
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
                {"phase": "head", "outcome": "FAIL", "failure_kind": "assertion", "revision": head_sha, "test_sha256": test_sha},
                {"phase": "head_rerun_2", "outcome": "FAIL", "failure_kind": "assertion", "revision": head_sha, "test_sha256": test_sha},
            ]
            if is_catch
            else []
        ),
        "rerun_agreement": True,
        "wall_clock_s": 1.25,
    }
    return receipt


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


class AtomicSelectPairsTests(unittest.TestCase):
    def test_numstat_filters_and_screened_out_accounting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "t@example.com")
            _git(repo, "config", "user.name", "Test")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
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

            # 1: small single-file PR (eligible)
            merge_pr("small", {"app.py": "x = 2\n"})
            # 2: large PR (>5 changed lines)
            merge_pr("large", {"app.py": "\n".join(f"x{i} = {i}" for i in range(10)) + "\n"})
            # 3: multi-file PR (>1 py file)
            merge_pr("multi", {"a.py": "a = 1\n", "b.py": "b = 2\n"})
            # 4: excluded path glob
            merge_pr("vendor", {"app.py": "x = 3\n", "vendor/gen.py": "v = 1\n"})
            # 5: binary + tiny py change (binary skipped from line sum)
            merge_pr("binary", {"app.py": "x = 4\n", "blob.bin": b"\x00\x01\x02\xff"})

            pairs_all, screened_all = select_pairs(
                repo, 10, since="2020-01-01", until="2030-01-01"
            )
            self.assertEqual(len(pairs_all), 5)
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
            self.assertEqual(len(pairs_atomic), 2)
            self.assertEqual(screened_atomic, 3)


class RedactCandidatePathTests(unittest.TestCase):
    def test_redacts_runner_and_windows_paths(self) -> None:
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
    def test_candidate_upload_step_uses_warn_and_keeps_primary_error(self) -> None:
        for wf_name in ("ga73-pr-pilot.yml", "ga73-default-bugs.yml"):
            doc = yaml.safe_load((ROOT / ".github" / "workflows" / wf_name).read_text(encoding="utf-8"))
            job = next(iter(doc["jobs"].values()))
            steps = job["steps"]
            uploads = [s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
            self.assertEqual(len(uploads), 2, wf_name)
            self.assertEqual(uploads[0]["with"]["if-no-files-found"], "error")
            self.assertEqual(uploads[1]["with"]["if-no-files-found"], "warn")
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
        for v in ("not_caught", "non_discriminating", "refuted", "collection_catch", "inconclusive", "error", "refusal", None):
            self.assertEqual(interop.verdict_to_interop_status(v), "not_established")
            self.assertEqual(
                interop.verdict_to_interop_status(v, replay_failed=True),
                "not_established",
            )

    def test_public_key_id_matches_boundaryattest_official_vector(self) -> None:
        # Official raw Ed25519 key from BoundaryAttest examples/interop-v0.2/test-vectors/public-key.pem
        der = base64.b64decode("MCowBQYDK2VwAyEAlgSs6PSVn/V3IvasO3koh0pX3/jV11vET5gZOaEh1yw=")
        self.assertTrue(der.startswith(interop.SPKI_ED25519_PREFIX))
        raw_pub = der[-32:]
        self.assertEqual(
            interop.public_key_id_from_raw(raw_pub),
            "sha256:a3fc65e43c26d006f58b2efabd7ad3c4cd940fe6bd903ed2fdb38d1714b2319e",
        )

    def test_export_rejects_tampered_receipt_and_handles_missing_rfc8785(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            key = Path(td) / "k.pem"
            signed = sign_evidence(_make_sample_receipt("proven_catch", confined=True), key_path=key)
            tampered = json.loads(json.dumps(signed))
            tampered["verdict"] = "inconclusive"
            with self.assertRaises(ValueError):
                interop.export_interop_receipt(tampered, signing_key=key)

            with (
                mock.patch.object(interop, "HAS_RFC8785", False),
                mock.patch.object(interop, "rfc8785", None),
                self.assertRaises(interop.InteropDependencyError),
            ):
                interop.export_interop_receipt(signed, signing_key=key)

    def test_export_envelope_and_signature_with_jcs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            key = Path(td) / "k.pem"
            signed = sign_evidence(_make_sample_receipt("inconclusive", confined=False), key_path=key)
            fake_jcs = SimpleNamespace(
                dumps=lambda obj: json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            )
            with (
                mock.patch.object(interop, "HAS_RFC8785", True),
                mock.patch.object(interop, "rfc8785", fake_jcs),
            ):
                env = interop.export_interop_receipt(
                    signed,
                    signing_key=key,
                    timestamp="2026-12-27T00:00:00.000Z",
                    backend="vendored",
                )
            self.assertEqual(set(env.keys()), {"claim", "signature", "public_key_id"})
            claim = env["claim"]
            self.assertEqual(claim["receipt_version"], "0.2")
            self.assertEqual(claim["receipt_role"], "client_observed")
            self.assertEqual(claim["status"], "not_established")
            self.assertEqual(claim["metadata"]["vsa_projection_status"], "blocked_per_boundaryattest_32")
            self.assertNotIn("repo_path", json.dumps(claim))
            # Verify Ed25519 signature bytes using vendored public key
            seed = interop.get_or_create_signing_key(key)
            pub = _ed25519.secret_to_public(seed)
            sig = base64.b64decode(env["signature"])
            msg = fake_jcs.dumps(claim)
            self.assertTrue(_ed25519.verify(pub, msg, sig))
            self.assertEqual(
                env["public_key_id"],
                "sha256:" + hashlib.sha256(interop.SPKI_ED25519_PREFIX + pub).hexdigest(),
            )

    def test_cli_parser_exposes_export_interop(self) -> None:
        args = build_parser().parse_args(
            ["export-interop", "r.json", "--format", "boundaryattest-v0.2", "--replay-failed", "-o", "out.json"]
        )
        self.assertEqual(args.command, "export-interop")
        self.assertEqual(args.fmt, "boundaryattest-v0.2")
        self.assertTrue(args.replay_failed)
        self.assertEqual(args.output, "out.json")


if __name__ == "__main__":
    unittest.main()
