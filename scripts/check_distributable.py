"""Reconcile packaged source bytes and rehearse the exact wheel without publishing."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import tarfile
import tempfile
import tomllib
import venv
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("jittest_build_identity", ROOT / "build_identity.py")
if SPEC is None or SPEC.loader is None:
    raise ValueError("build identity helper unavailable")
IDENTITY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(IDENTITY)


def reconcile(wheel: Path, root: Path = ROOT) -> dict[str, str]:
    """No missing, changed or unexpected runtime package files are accepted."""
    source = {
        "jittest/" + p.relative_to(root / "src/jittest").as_posix(): p.read_bytes()
        for p in (root / "src/jittest").rglob("*")
        if p.is_file() and IDENTITY.is_build_input(p.relative_to(root).as_posix())
    }
    if (root / "schemas").is_dir():
        source.update({
            "jittest/schemas/" + p.relative_to(root / "schemas").as_posix(): p.read_bytes()
            for p in (root / "schemas").rglob("*")
            if p.is_file() and IDENTITY.is_build_input(p.relative_to(root).as_posix())
        })
    with zipfile.ZipFile(wheel) as archive:
        packaged = {n: archive.read(n) for n in archive.namelist()
                    if n.startswith("jittest/") and not n.endswith("/")
                    and n != "jittest/_build_provenance.json"}
    if source != packaged:
        raise ValueError("wheel package bytes do not match source")
    return {n: hashlib.sha256(b).hexdigest() for n, b in sorted(source.items())}


def reconcile_sdist(sdist: Path, wheel: Path) -> dict:
    """Require sdist package bytes and runtime build identity to match the wheel."""
    with zipfile.ZipFile(wheel) as archive:
        packaged = {n: archive.read(n) for n in archive.namelist()
                    if n.startswith("jittest/") and not n.endswith("/")}
        provenance = json.loads(packaged["jittest/_build_provenance.json"])
    with tarfile.open(sdist) as archive:
        sources = {}
        build_inputs = {}
        for member in archive.getmembers():
            parts = Path(member.name).parts
            relative = "/".join(parts[1:])
            if IDENTITY.is_build_input(relative):
                if member.issym() or member.islnk():
                    raise ValueError("sdist build inputs cannot be symlinks")
                if member.isfile():
                    if relative in build_inputs:
                        raise ValueError("duplicate source archive build input")
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise ValueError("missing source archive build input")
                    build_inputs[relative] = hashlib.sha256(stream.read()).hexdigest()
            if len(parts) >= 4 and parts[1:3] == ("src", "jittest") and member.isfile():
                name = "/".join(parts[2:])
                if IDENTITY.is_build_input(relative) or name == "jittest/_build_provenance.json":
                    if name in sources:
                        raise ValueError("duplicate source archive member")
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise ValueError("missing source archive package input")
                    sources[name] = stream.read()
            elif len(parts) >= 3 and parts[1] == "schemas" and member.isfile():
                name = "jittest/" + relative
                if IDENTITY.is_build_input(relative):
                    if name in sources:
                        raise ValueError("duplicate source archive member")
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise ValueError("missing source archive package input")
                    sources[name] = stream.read()
    if sources != packaged:
        raise ValueError("sdist package bytes or build identity differ from wheel")
    return IDENTITY.validate_manifest(dict(sorted(build_inputs.items())), provenance)


def assert_attempt_census(snapshot: dict, journal: Path, *, expected_base: str,
                          expected_head: str, expected_sources: dict[str, str]) -> None:
    """Independent consumer check of exported census, never a semantic oracle."""
    if snapshot.get("schema_version") != "default-attempt-census-1.0":
        raise ValueError("missing census schema")
    if snapshot.get("state") != "finished" or snapshot.get("denominator_known") is not True:
        raise ValueError("census not complete with a known denominator")
    body = journal.read_bytes()
    records = [json.loads(line) for line in body.splitlines()]
    if (hashlib.sha256(body).hexdigest() != snapshot.get("journal_sha256")
            or len(records) != snapshot.get("journal_records")
            or [x.get("sequence") for x in records] != list(range(1, len(records) + 1))
            or any(x.get("run_id") != snapshot.get("run_id") for x in records)):
        raise ValueError("census journal digest or sequence mismatch")
    candidates = snapshot.get("candidates", [])
    if {c["selector"] for c in candidates} != set(expected_sources) or len(candidates) != len(expected_sources):
        raise ValueError("census candidate denominator mismatch")
    for candidate in candidates:
        material = {k: candidate[k] for k in ("selector", "base_sha", "head_sha", "base_ref",
                    "head_ref", "candidate_sha256", "candidate_bytes")}
        digest = hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if (candidate["base_sha"] != expected_base or candidate["head_sha"] != expected_head
                or candidate["candidate_sha256"] != expected_sources[candidate["selector"]]
                or candidate["material_sha256"] != digest
                or candidate["state"] != "finished" or not candidate["disposition"]):
            raise ValueError("census candidate material or disposition mismatch")


def rehearse_receipts(python: Path, work: Path, env: dict, expected_build: dict | None = None,
                      evidence_out: Path | None = None) -> dict:
    """Only our own harmless fixture executes on host; not a confinement proof."""
    repo = work / "fixture"
    repo.mkdir()

    def command(args, expected=0, cwd=work):
        result = subprocess.run(args, cwd=cwd, env=env, timeout=60,
                                capture_output=True, text=True,
                                encoding="utf-8", errors="replace")
        if result.returncode != expected:
            raise ValueError(f"rehearsal expected exit {expected}, got {result.returncode}: "
                             f"{result.stderr[-500:]}")
        return result.stdout.strip()

    def git(*args):
        return command(["git", *args], cwd=repo)
    git("init", "-q")
    git("config", "user.name", "Jittest Harmless Release Fixture")
    git("config", "user.email", "fixture@example.invalid")
    # Inert origin identity only: no clone, fetch, push or credentials.
    git("remote", "add", "origin", "https://github.com/jittest-fixtures/harmless-release.git")
    (repo / "calc.py").write_text("def double(x):\n    return x * 2\n")
    test = repo / "test_calc.py"
    test.write_text("from calc import double\n\ndef test_double():\n    assert double(2) == 4\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (repo / "calc.py").write_text("def double(x):\n    return x * 3\n")
    git("add", ".")
    git("commit", "-qm", "head")
    head = git("rev-parse", "HEAD")
    # Public deterministic fixture key only; never used for production trust.
    key = work / "PUBLIC_TEST_ONLY.seed"
    key.write_bytes(bytes(range(32)))
    key.chmod(0o600)
    receipt = work / "receipt.json"
    cli = [str(python), "-m", "jittest"]
    command(cli + ["verify", "--repo", str(repo), "--base", base, "--head", head,
                   "--test", "test_calc.py", "--reruns", "2", "--timeout", "5",
                   "--sandbox-mode", "off", "--signing-key", str(key),
                   "--output", str(receipt), "--json"])
    data = json.loads(receipt.read_text())
    census = data.get("attempt_census", {})
    census_dir = work / "census" / census.get("run_id", "missing")
    snapshot = json.loads((census_dir / "snapshot.json").read_text())
    if snapshot != census:
        raise ValueError("installed receipt census differs from snapshot")
    assert_attempt_census(snapshot, census_dir / "journal.jsonl", expected_base=base,
                          expected_head=head, expected_sources={"test_calc.py": hashlib.sha256(test.read_bytes()).hexdigest()})
    if not census["candidates"][0]["execution_observed"]:
        raise ValueError("installed CLI census has no observed execution")

    if data["verdict"] != "proven_catch":
        raise ValueError("installed verifier failed harmless assertion regression")
    if expected_build is not None:
        expected_identity = {key: expected_build[key] for key in ("source_sha", "working_diff_sha256")}
        observed = data["provenance"]
        if (observed.get("tool_build_provenance") != expected_identity
                or observed.get("tool_commit_sha") != expected_identity["source_sha"]
                or observed.get("tool_dirty") is not (expected_identity["working_diff_sha256"] != IDENTITY.EMPTY_SHA256)):
            raise ValueError("installed signed receipt lost or changed packaged build identity")
    signer = "03a107bff3ce10be1d70dd18e74bc09967e4d6309ba50d5f1ddc8664125531b8"
    if data["signature"]["verifying_key"] != signer:
        raise ValueError("producer signer differs from externally fixed test key")
    checks = ["--expected-signer", signer, "--strict-signer", "--expected-base", base,
              "--expected-head", head, "--expected-test-sha256",
              hashlib.sha256(test.read_bytes()).hexdigest(),
              "--expected-repo", "github.com/jittest-fixtures/harmless-release"]
    command(cli + ["verify-receipt", str(receipt), *checks])
    command(cli + ["verify-receipt", str(receipt), *checks, "--require-confined"], 7)
    bad_head = checks.copy()
    bad_head[bad_head.index("--expected-head") + 1] = "f" * 40
    command(cli + ["verify-receipt", str(receipt), *bad_head], 6)
    bad_signer = checks.copy()
    bad_signer[bad_signer.index("--expected-signer") + 1] = "f" * 64
    command(cli + ["verify-receipt", str(receipt), *bad_signer], 3)
    action_env = {**env, "JITTEST_BASE": base, "JITTEST_HEAD": head,
                  "JITTEST_REPO_PATH": str(repo), "JITTEST_SANDBOX_MODE": "off",
                  "JITTEST_POLICY": "strict", "GITHUB_EVENT_NAME": "push",
                  "JITTEST_OUTPUT_DIR": str(work / "action-evidence")}
    # Make the test file genuinely changed in HEAD, as the Action selects diffs.
    test.write_text(test.read_text() + "# harmless Action candidate modification\n")
    git("add", "test_calc.py")
    git("commit", "-qm", "changed candidate for installed Action")
    action_head = git("rev-parse", "HEAD")
    action_env["JITTEST_HEAD"] = action_head
    result = subprocess.run([str(python), "-m", "jittest.action"], cwd=work,
                            env=action_env, timeout=60, capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise ValueError("installed Action census rehearsal failed: " + result.stderr[-500:])
    action_snapshots = list((work / "action-evidence" / "census").glob("*/snapshot.json"))
    action_snapshot = next(json.loads(p.read_text()) for p in action_snapshots
                           if json.loads(p.read_text())["entrypoint"] == "action")
    assert_attempt_census(action_snapshot,
                          work / "action-evidence" / "census" / action_snapshot["run_id"] / "journal.jsonl",
                          expected_base=base, expected_head=action_head,
                          expected_sources={"test_calc.py": hashlib.sha256(test.read_bytes()).hexdigest()})
    data["wall_clock_s"] = 99999
    tampered = work / "tampered.json"
    tampered.write_text(json.dumps(data))
    command(cli + ["verify-receipt", str(tampered), *checks], 2)
    if evidence_out is not None:
        import shutil
        evidence_out.mkdir(parents=True, exist_ok=True)
        shutil.copy2(receipt, evidence_out / "receipt.json")
        shutil.copytree(work / "census", evidence_out / "cli-census", dirs_exist_ok=True)
        shutil.copytree(work / "action-evidence", evidence_out / "action-evidence", dirs_exist_ok=True)
    return {"fresh_assertion_roundtrip": True, "tamper_wrong_signer_wrong_head_rejected": True,
            "unconfined_claim_rejected_when_required": True,
            "packaged_identity_preserved_in_signed_receipt": expected_build is not None,
            "actual_cli_and_action_attempt_census": True,
            "qualification_scope": "own_harmless_host_fixture_not_confined_execution"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    parser.add_argument("--out", type=Path, default=Path("candidate-manifest.json"))
    args = parser.parse_args()
    wheels = list(args.dist.glob("*.whl"))
    sdists = list(args.dist.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        parser.error("dist must contain exactly one wheel and one sdist")
    wheel = wheels[0].resolve()
    source_files = reconcile(wheel)
    provenance = reconcile_sdist(sdists[0], wheel)
    expected_provenance = IDENTITY.build_provenance(ROOT)
    source_sha = expected_provenance["source_sha"]
    diff_hash = expected_provenance["working_diff_sha256"]
    if provenance != expected_provenance:
        raise ValueError("packaged source identity differs from current build source")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("PYTHON", "JITTEST", "GITHUB", "GIT_")) and k not in
           {"MELIOUS_API_KEY", "GITHUB_TOKEN", "GIT_AUTH_TOKEN"}}
    with tempfile.TemporaryDirectory(prefix="jittest-wheel-") as temp:
        work = Path(temp)
        venv.EnvBuilder(with_pip=True).create(work / "venv")
        python = work / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run([str(python), "-m", "pip", "install", "--no-deps", str(wheel)],
                       cwd=work, env=env, check=True, timeout=120, capture_output=True)
        # Running outside checkout with no PYTHONPATH ensures installed bytes,
        # not an editable source tree, supply both commands.
        for command in (["--version"], ["verify", "--help"], ["verify-receipt", "--help"]):
            result = subprocess.run([str(python), "-m", "jittest", *command],
                                    cwd=work, env=env, check=True, timeout=30,
                                    capture_output=True, text=True,
                                    encoding="utf-8", errors="replace")
            if command == ["--version"] and version not in result.stdout:
                raise ValueError("installed version mismatch")
        probe = subprocess.run(
            [str(python), "-c", "import jittest; print(jittest.__file__)"],
            cwd=work, env=env, check=True, timeout=30, capture_output=True, text=True,
            encoding="utf-8", errors="replace")
        if str(work / "venv") not in probe.stdout:
            raise ValueError("source checkout shadowed installed wheel")
        receipt_rehearsal = rehearse_receipts(python, work, env, provenance,
                                               args.out.resolve().parent / "distributable-evidence")
    manifest = {
        "qualification_scope": "exact_package_bytes_clean_install_receipt_contract_not_confined_e2e",
        "version": version,
        "source_sha": source_sha,
        "working_diff_sha256": diff_hash,
        "packaged_build_provenance": provenance,
        "receipt_rehearsal": receipt_rehearsal,
        "source_files": source_files,
        "artifacts": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in [wheel, sdists[0]]},
        "clean_install_smoke": True,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    print(json.dumps({k: v for k, v in manifest.items() if k != "source_files"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())