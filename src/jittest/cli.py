"""Command line interface. argparse, because a CI tool has no business dragging
Typer, Click and Rich into somebody else's dependency graph.

    jittest run --base main --head HEAD
    jittest run --dry-run          # whole pipeline, no model, no key, no cost
    jittest oracles --changed      # assertion-strength scan, no key, no cost
    jittest doctor                 # can this environment run jittest?
    jittest stats                  # what the ledger has learned
    jittest outcome <hash> fixed_code
    jittest export corpus.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from . import __version__
from .config import load_config
from .execute import detect_runner
from .ledger import HUMAN_OUTCOMES, Ledger
from .llm import LLMError, build_llm
from .oracles import OracleScanError, scan_changed, scan_paths
from .oracles import to_markdown as oracles_markdown
from .oracles import to_terminal as oracles_terminal
from .pipeline import run as run_pipeline
from .report import to_markdown, to_terminal


def _add_run_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--repo", default=".", help="path to the git repository")
    p.add_argument("--base", default=os.getenv("JITTEST_BASE", "origin/main"))
    p.add_argument("--head", default=os.getenv("JITTEST_HEAD", "HEAD"))
    p.add_argument("--model", default=None)
    p.add_argument(
        "--candidates", type=int, default=None, help="candidate tests generated per target"
    )
    p.add_argument("--max-targets", type=int, default=None)
    p.add_argument("--risk-threshold", type=float, default=None)
    p.add_argument("--budget", type=float, default=None, help="hard USD cap")
    p.add_argument("--timeout", type=int, default=None, help="per test run, seconds")
    p.add_argument("--reruns", type=int, default=None, help="flakiness reruns on head (default 2)")
    p.add_argument("--latent", action="store_true", help="also report faults that fail on base too")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="run everything with a stub model: no API key, no cost",
    )
    p.add_argument(
        "--no-persist-candidates",
        action="store_false",
        dest="persist_candidates",
        default=None,
        help="do not persist generated candidate source code to disk",
    )
    p.add_argument("--comment", action="store_true", help="upsert a PR comment")
    p.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="exit 1 when a confident regression is found",
    )
    p.add_argument("--json", dest="as_json", action="store_true")
    p.add_argument(
        "--markdown",
        metavar="PATH",
        default=None,
        help="also write the markdown report to this file",
    )
    p.add_argument(
        "--telemetry-json",
        metavar="PATH",
        default=None,
        help="write one JSON object per candidate to this file",
    )
    p.add_argument("--quiet", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jittest",
        description="Differential test-execution gate with Ed25519-signed receipts (zero-LLM verify + optional hybrid generator).",
    )
    parser.add_argument("--version", action="version", version=f"jittest {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    _add_run_args(sub.add_parser("run", help="analyse a diff"))

    oa = sub.add_parser(
        "oracles", help="classify the assertion strength of test code (no model, no cost)"
    )
    oa.add_argument("paths", nargs="*", help="test files or directories; omit to scan the diff")
    oa.add_argument("--repo", default=".")
    oa.add_argument("--base", default=os.getenv("JITTEST_BASE", "origin/main"))
    oa.add_argument("--head", default=os.getenv("JITTEST_HEAD", "HEAD"))
    oa.add_argument(
        "--changed",
        action="store_true",
        help="scan only test files changed between --base and --head",
    )
    oa.add_argument("--json", dest="as_json", action="store_true")
    oa.add_argument(
        "--markdown", metavar="PATH", default=None, help="write the markdown report to this file"
    )
    oa.add_argument("--comment", action="store_true", help="upsert the report as a PR comment")
    oa.add_argument(
        "--fail-under",
        type=float,
        default=None,
        help="exit 1 when the strong-oracle rate is below this (0..1)",
    )
    oa.add_argument("--quiet", action="store_true")

    st = sub.add_parser("stats", help="summarise the local ledger")
    st.add_argument("--repo", default=".")
    st.add_argument("--json", dest="as_json", action="store_true")

    ex = sub.add_parser("export", help="export the corpus as JSONL")
    ex.add_argument("out")
    ex.add_argument("--repo", default=".")
    ex.add_argument(
        "--with-source",
        action="store_true",
        help="include repo names and test code (off by default)",
    )

    oc = sub.add_parser("outcome", help="label what a human did with a finding")
    oc.add_argument("test_hash")
    oc.add_argument("outcome", choices=list(HUMAN_OUTCOMES))
    oc.add_argument("--note", default="")
    oc.add_argument("--repo", default=".")

    vf = sub.add_parser(
        "verify",
        help="execute test across paired base/head commits and emit signed evidence artifact",
    )
    vf.add_argument("--repo", default=".", help="path to git repository or owner/repo")
    vf.add_argument("--base", default=None, help="base commit/ref")
    vf.add_argument("--head", default=None, help="head commit/ref")
    vf.add_argument(
        "--pr", default=None, help="PR number to resolve base and head SHAs automatically"
    )
    vf.add_argument("--test", "-t", required=True, help="path to test file")
    vf.add_argument(
        "--path", default=".", help="relative directory path within repo (for monorepos)"
    )
    vf.add_argument("--output", "-o", default=None, help="path to output evidence JSON artifact")
    vf.add_argument(
        "--no-sandbox",
        "--allow-unconfined",
        dest="no_sandbox",
        action="store_true",
        help="disable container/namespace isolation (non-production debugging only)",
    )
    vf.add_argument(
        "--signing-key",
        default=None,
        help="path to an Ed25519 private key (PKCS#8 PEM or raw 32-byte seed). "
        "Created if absent; an unusable key is an error, never a silent fallback.",
    )
    vf.add_argument(
        "--sandbox-mode",
        choices=["auto", "required", "off"],
        default=None,
        help="sandbox isolation mode: auto, required, or off",
    )
    vf.add_argument("--timeout", type=int, default=60, help="per test run timeout in seconds")
    vf.add_argument("--reruns", type=int, default=2, help="flakiness reruns on head")
    vf.add_argument("--json", dest="as_json", action="store_true")

    vr = sub.add_parser(
        "verify-receipt",
        help="verify the Ed25519 signature of an evidence artifact, offline, "
        "using the public key carried inside it",
    )
    vr.add_argument("artifact", help="path to evidence JSON artifact")
    vr.add_argument(
        "--expected-signer",
        default=None,
        help="verifying key hex, fingerprint prefix, or path to allowlist file",
    )
    vr.add_argument("--expected-base", default=None, help="expected PR base commit SHA")
    vr.add_argument("--expected-head", default=None, help="expected PR head commit SHA")
    vr.add_argument(
        "--expected-test-sha256", default=None, help="expected test file source SHA-256"
    )
    vr.add_argument(
        "--expected-repo", default=None, help="expected repository path, canonical identity, or URL"
    )
    vr.add_argument(
        "--strict-signer",
        action="store_true",
        help="require trusted signer (exit non-zero on unverified)",
    )
    vr.add_argument(
        "--require-confined",
        action="store_true",
        help="require execution inside a confined sandbox boundary",
    )
    vr.add_argument("--json", dest="as_json", action="store_true")

    xp = sub.add_parser(
        "explain",
        help="explain a receipt in plain language: verdict, five verification facts, and "
        "the one hint that unblocks a refusal",
    )
    xp.add_argument("artifact", help="path to evidence JSON artifact")
    xp.add_argument("--expected-signer", default=None)
    xp.add_argument("--expected-base", default=None, help="expected PR base commit SHA")
    xp.add_argument("--expected-head", default=None, help="expected PR head commit SHA")
    xp.add_argument(
        "--expected-test-sha256", default=None, help="expected test file source SHA-256"
    )
    xp.add_argument(
        "--expected-repo", default=None, help="expected repository path, canonical identity, or URL"
    )
    xp.add_argument("--strict-signer", action="store_true")
    xp.add_argument("--require-confined", action="store_true")
    xp.add_argument("--json", dest="as_json", action="store_true")

    dr = sub.add_parser("doctor", help="check that this environment can run jittest")
    dr.add_argument("--repo", default=".")

    ei = sub.add_parser(
        "export-interop",
        help="verify a receipt and export a signed BoundaryAttest Interop v0.2 envelope",
    )
    ei.add_argument("artifact", help="path to jittest evidence JSON receipt")
    ei.add_argument(
        "--format",
        dest="fmt",
        choices=["boundaryattest-v0.2"],
        default="boundaryattest-v0.2",
        help="target interoperability profile",
    )
    ei.add_argument("--output", "-o", default=None, help="write envelope JSON to path")
    ei.add_argument("--signing-key", default=None, help="Ed25519 private key path")
    ei.add_argument(
        "--create-key",
        action="store_true",
        help="allow creating a new Ed25519 key if --signing-key does not exist",
    )
    ei.add_argument("--expected-signer", default=None)
    ei.add_argument("--expected-base", default=None)
    ei.add_argument("--expected-head", default=None)
    ei.add_argument("--expected-test-sha256", default=None)
    ei.add_argument("--expected-repo", default=None)
    ei.add_argument("--strict-signer", action="store_true")
    ei.add_argument("--require-confined", action="store_true")
    ei.add_argument(
        "--server-attested",
        action="store_true",
        help="emit receipt_role='server_attested' (requires trusted --expected-signer)",
    )
    ei.add_argument(
        "--allow-legacy-supported",
        action="store_true",
        help="allow exporting schema 2.0 catch verdicts as 'supported'",
    )
    ei.add_argument(
        "--replay-failed",
        action="store_true",
        help="mark a claimed catch verdict as 'contradicted' after failed replay",
    )
    ei.add_argument(
        "--replay-evidence-sha256",
        default=None,
        help="64-hex SHA-256 digest of independent replay evidence (required with --replay-failed)",
    )
    ei.add_argument(
        "--export-public-key",
        default=None,
        help="write the exporter's SPKI PEM public key to this path",
    )
    ei.add_argument(
        "--backend",
        choices=["vendored", "cryptography"],
        default=None,
        help="Ed25519 signing backend",
    )

    act = sub.add_parser("action", help="run GitHub Action PR verification workflow")
    act.add_argument("--repo", default=".")
    act.add_argument("--pr", default=None)
    act.add_argument("--sandbox", default=None)

    sub.add_parser("version", help="print the version")
    return parser


def _cmd_run(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    cfg = load_config(
        repo,
        overrides={
            "model": args.model,
            "candidates_per_target": args.candidates,
            "max_targets": args.max_targets,
            "risk_threshold": args.risk_threshold,
            "budget_usd": args.budget,
            "timeout_s": args.timeout,
            "reruns": args.reruns,
            "latent_mode": True if args.latent else None,
            "fail_on_regression": True if args.fail_on_regression else None,
            "persist_candidates": args.persist_candidates,
        },
    )

    from .github import pr_context, upsert_pr_comment

    pr_title, pr_body = pr_context()

    try:
        llm = build_llm(
            cfg.model,
            dry_run=args.dry_run,
            budget_usd=cfg.budget_usd,
            temperature=cfg.temperature,
            cache_path=repo / cfg.cache_path,
            request_ceiling=cfg.max_targets * cfg.candidates_per_target + 5,
        )
    except LLMError as exc:
        print(f"jittest: {exc}", file=sys.stderr)
        return 2

    emit = (lambda m: None) if args.quiet else (lambda m: print(f"  {m}", file=sys.stderr))
    report = run_pipeline(
        repo,
        args.base,
        args.head,
        cfg,
        llm,
        pr_title=pr_title,
        pr_body=pr_body,
        pr_ref=os.getenv("JITTEST_PR_NUMBER", ""),
        on_event=emit,
    )

    markdown = to_markdown(report)
    if args.as_json:
        print(json.dumps(report.as_dict(), indent=2))
    else:
        print(to_terminal(report))

    if args.markdown:
        try:
            Path(args.markdown).write_text(markdown or "", encoding="utf-8")
        except OSError as exc:
            print(f"  warning: could not write markdown to {args.markdown}: {exc}", file=sys.stderr)

    if args.telemetry_json:
        # Side-channel output must never lose a finding that was already proven.
        try:
            tel_path = Path(args.telemetry_json)
            tel_path.parent.mkdir(parents=True, exist_ok=True)
            with tel_path.open("w", encoding="utf-8") as tfh:
                for tel in report.telemetry:
                    tfh.write(tel.as_jsonl() + "\n")
        except OSError as exc:
            print(
                f"  warning: could not write telemetry to {args.telemetry_json}: {exc}",
                file=sys.stderr,
            )

    if args.comment:
        # Posting is the LAST step and the least important one: the analysis is
        # finished and has already been printed to stdout. A GitHub outage, a
        # revoked token, an absent `gh` binary, or a malformed API response must
        # never convert a completed run into a non-zero exit - that is exactly
        # how a real, proven regression gets thrown away as "CI is broken".
        # Same family as Defect 29 (unguarded GITHUB_OUTPUT). Premortem P3-13.
        try:
            comment_status = upsert_pr_comment(markdown)
        except Exception as exc:
            comment_status = f"failed to comment: {exc!r}"
        print(f"  github: {comment_status}", file=sys.stderr)

    if os.getenv("GITHUB_OUTPUT"):
        # A CI runner with an unwritable or stale GITHUB_OUTPUT path must not
        # turn a completed analysis into a crash with a non-zero exit code.
        try:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
                fh.write(f"regressions={'true' if report.has_regression else 'false'}\n")
                fh.write(f"findings={len(report.findings)}\n")
                fh.write(f"cost_usd={report.cost_usd:.4f}\n")
        except OSError as exc:
            print(f"  warning: could not write GITHUB_OUTPUT: {exc}", file=sys.stderr)

    if (args.fail_on_regression or cfg.fail_on_regression) and report.has_regression:
        return 1
    return 0


def _cmd_oracles(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    try:
        if args.paths and not args.changed:
            report = scan_paths(repo, list(args.paths))
        else:
            report = scan_changed(repo, args.base, args.head)
    except OracleScanError as exc:
        print(f"jittest: {exc}", file=sys.stderr)
        return 2

    markdown = oracles_markdown(report)
    if args.as_json:
        print(json.dumps(report.as_dict(), indent=2))
    elif not args.quiet:
        print(oracles_terminal(report))

    if args.markdown:
        try:
            Path(args.markdown).write_text(markdown, encoding="utf-8")
        except OSError as exc:
            print(f"  warning: could not write markdown to {args.markdown}: {exc}", file=sys.stderr)

    if args.comment:
        # Same rule as `run`: the scan is already complete and printed, so a
        # GitHub failure must not turn a finished analysis into a red build.
        from .github import upsert_pr_comment

        try:
            status = upsert_pr_comment(markdown)
        except Exception as exc:
            status = f"failed to comment: {exc!r}"
        print(f"  github: {status}", file=sys.stderr)

    if os.getenv("GITHUB_OUTPUT"):
        try:
            rate = report.strong_rate
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
                fh.write(f"oracle_tests={report.total}\n")
                fh.write(f"oracle_strong={report.strong}\n")
                fh.write(f"oracle_weak={report.weak}\n")
                fh.write(f"oracle_strong_rate={'' if rate is None else f'{rate:.4f}'}\n")
        except OSError as exc:
            print(f"  warning: could not write GITHUB_OUTPUT: {exc}", file=sys.stderr)

    # A gate must never fire on an absence of evidence. `strong_rate` is None
    # when no test function was scanned at all, and "nothing was measured" is
    # not the same claim as "everything measured was weak".
    if (
        args.fail_under is not None
        and report.strong_rate is not None
        and report.strong_rate < args.fail_under
    ):
        print(
            f"jittest: strong-oracle rate {report.strong_rate:.2f} is below "
            f"the required {args.fail_under:.2f}",
            file=sys.stderr,
        )
        return 1
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.repo))
    with Ledger(Path(args.repo) / cfg.ledger_path) as ledger:
        stats = ledger.stats()
    if args.as_json:
        print(json.dumps(stats, indent=2))
        return 0
    print("jittest ledger")
    for key, value in stats.items():
        print(f"  {key:22} {value}")
    if not stats["labelled"]:
        print("\n  No human outcomes recorded yet, so the precision numbers above")
        print("  are unknown rather than good. Label findings with `jittest outcome`.")
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.repo))
    with Ledger(Path(args.repo) / cfg.ledger_path) as ledger:
        n = ledger.export_jsonl(args.out, anonymise=not args.with_source)
    print(
        f"wrote {n} record(s) to {args.out} ({'with source' if args.with_source else 'anonymised'})"
    )
    return 0


def _cmd_outcome(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.repo))
    with Ledger(Path(args.repo) / cfg.ledger_path) as ledger:
        n = ledger.mark_outcome_by_hash(args.test_hash, args.outcome, args.note)
    print(f"labelled {n} record(s) as {args.outcome}")
    return 0 if n else 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    cfg = load_config(repo)
    ok = True

    def check(label: str, passed: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and passed
        print(f"  [{'ok  ' if passed else 'FAIL'}] {label}{(' - ' + detail) if detail else ''}")

    print(f"jittest {__version__} doctor")
    check("python >= 3.11", sys.version_info >= (3, 11), sys.version.split()[0])

    from .diff import git_env

    git = subprocess.run(
        ["git", "--version"],
        capture_output=True,
        text=True,
        errors="replace",
        env=git_env(),
        timeout=60,
    )
    check("git available", git.returncode == 0, git.stdout.strip())

    inside = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        errors="replace",
        env=git_env(),
        timeout=60,
    )
    check("inside a git repository", inside.stdout.strip() == "true", str(repo))

    runner = detect_runner()
    using_pytest = "pytest" in " ".join(runner)
    print(f"  [ok  ] test runner: {'pytest' if using_pytest else 'built-in mini-runner'}")
    if not using_pytest:
        print("         pytest is not importable here, so the oracle will use the")
        print("         stdlib fallback, which does not support fixtures.")

    from .llm import HTTPLLM

    provider, _, model_name_part = cfg.model.partition("/")
    if not model_name_part:
        provider = "anthropic" if "claude" in cfg.model else "openai"
    explicit_base = os.getenv("JITTEST_API_BASE")
    try:
        key_candidates = HTTPLLM._key_candidates(provider, explicit_base=explicit_base)
        has_key = bool(HTTPLLM._find_key(provider, explicit_base=explicit_base))
        is_local_ollama = HTTPLLM._is_local_ollama(provider, explicit_base=explicit_base)
        api_base_error = ""
    except LLMError as exc:
        key_candidates = ["JITTEST_API_KEY"]
        has_key = False
        is_local_ollama = False
        api_base_error = str(exc)
    if api_base_error:
        check("model API base invalid", False, api_base_error)
    elif not has_key and is_local_ollama:
        print(
            f"  [ok  ] model API key not required for local ollama "
            f"({', '.join(key_candidates)} optional)"
        )
    else:
        checked = ", ".join(key_candidates)
        print(
            f"  [{'ok  ' if has_key else 'warn'}] model API key ({checked}) "
            f"{'found' if has_key else 'NOT found - only --dry-run will work'}"
        )
        if not has_key:
            print("         `jittest oracles` and `jittest verify` need no key; they work now.")

    # Check whether the configured model has known pricing.
    from .llm import price_for

    model_name = cfg.model.split("/")[-1] if "/" in cfg.model else cfg.model
    price = price_for(model_name) or price_for(cfg.model)
    if price:
        print(
            f"  [ok  ] model '{cfg.model}' is priced at "
            f"${price[0]:.2f}/${price[1]:.2f} per Mtok - dollar cap active"
        )
    else:
        print(
            f"  [warn] model '{cfg.model}' is unpriced - "
            f"request-count ceiling will be enforced instead of a dollar cap"
        )
        print(
            "         set JITTEST_MODEL_PRICE='<in>,<out>' (USD per "
            "million tokens) to restore the dollar cap"
        )

    print(
        f"  [ok  ] model {cfg.model}, budget ${cfg.budget_usd:.2f}, max targets {cfg.max_targets}"
    )
    print(f"  [ok  ] ledger {repo / cfg.ledger_path}")
    print(f"  [ok  ] {len(cfg.ignore)} ignore pattern(s)")

    # Sandbox honesty. A green doctor on a machine that cannot confine anything
    # is the lie this project exists to stop telling, so it is stated outright.
    from .sandbox import detect_backend

    backend = detect_backend()
    if backend == "none":
        print("  [warn] sandbox: NONE - no usable docker, podman or bubblewrap here")
        print("         sandbox-mode 'required' (the Action default) WILL REFUSE to execute")
        if sys.platform in ("win32", "darwin"):
            print("         Windows/macOS have no bubblewrap: install Docker Desktop, or run")
            print("         jittest in CI on ubuntu where the isolation-canaries job proves it")
    else:
        print(f"  [ok  ] sandbox: {backend} - candidates will be confined (network denied)")
    return 0 if ok else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    from .sandbox import SandboxUnavailable
    from .verify import VerifyRefusalError, make_refusal_receipt, verify_test

    repo = Path(args.repo).resolve() if Path(args.repo).exists() else args.repo
    test_spec = args.test
    if not isinstance(test_spec, str) or not test_spec.strip():
        print("jittest verify: refused - test path is required", file=sys.stderr)
        return 2

    test_file_part = test_spec.split("::", 1)[0]
    if not test_file_part.strip():
        print(
            "jittest verify: refused - test path is required before a pytest node ID",
            file=sys.stderr,
        )
        return 2

    # For local repositories, reject a directory immediately as an operational
    # refusal. Missing files are still handled by verify_test so its API and CLI
    # return the same precise message.
    if isinstance(repo, Path):
        local_test = Path(test_file_part)
        if not local_test.is_absolute():
            local_test = repo / local_test
        if local_test.exists() and not local_test.is_file():
            print(
                f"jittest verify: refused - test path is not a regular file: {local_test}",
                file=sys.stderr,
            )
            return 2

    base_ref = args.base
    head_ref = args.head

    if not base_ref and not head_ref and not args.pr:
        base_ref = os.getenv("JITTEST_BASE", "origin/main")
        head_ref = os.getenv("JITTEST_HEAD", "HEAD")

    out_path = args.output
    if not out_path and not args.as_json and isinstance(repo, Path):
        test_p = Path(test_file_part)
        try:
            rel_p = test_p.resolve().relative_to(repo)
            posix_rel = rel_p.as_posix()
        except (ValueError, AttributeError):
            posix_rel = test_p.as_posix()
        path_digest = hashlib.sha256(posix_rel.encode("utf-8")).hexdigest()[:12]
        out_path = repo / f"jittest-evidence-{test_p.stem}-{path_digest}.json"

    from .receipt import SigningKeyError

    try:
        evidence, exit_code = verify_test(
            repo_path=repo,
            base_ref=base_ref,
            head_ref=head_ref,
            pr_number=args.pr,
            test_file_path=test_spec,
            rel_path=args.path,
            output_path=out_path,
            timeout_s=args.timeout,
            reruns=args.reruns,
            no_sandbox=args.no_sandbox,
            sandbox_mode=getattr(args, "sandbox_mode", None),
            signing_key_path=args.signing_key,
        )
    except SigningKeyError as exc:
        # An unusable signing key is a refusal, not a fallback: a receipt signed by
        # some other key would silently misattribute authorship. No artifact is
        # written, and the reason is stated in one line rather than a traceback.
        print(f"jittest verify: cannot sign evidence - {exc}", file=sys.stderr)
        return 2
    except VerifyRefusalError as exc:
        print(f"jittest verify: refused - {exc}", file=sys.stderr)
        # Input/planning refusals keep the existing no-artifact contract. Once
        # execution has started, preserve its safe phase history in a signed
        # refusal, without changing the API's typed-exception contract.
        if exc.verification_phases and isinstance(repo, Path):
            try:
                evidence = make_refusal_receipt(
                    repo_path=repo, base_ref=base_ref, head_ref=head_ref,
                    test_file_path=local_test, refusal=exc.reason,
                    sbx_plan=exc.sandbox_plan, signing_key_path=args.signing_key,
                    output_path=out_path, rel_path=args.path,
                    verification_phases=exc.verification_phases,
                )
                if args.as_json:
                    print(json.dumps(evidence, indent=2))
            except (SigningKeyError, OSError, ValueError) as receipt_exc:
                print(f"jittest verify: cannot write refusal evidence - {receipt_exc}",
                      file=sys.stderr)
        return 2
    except (SandboxUnavailable, OSError, ValueError) as exc:
        print(f"jittest verify: refused - {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(evidence, indent=2))
    else:
        print(
            f"jittest verify: {evidence['verdict_text']} (disposition: {evidence['disposition']})"
        )
        if out_path:
            print(f"Signed evidence written to: {out_path}")

    return exit_code


def _cmd_verify_receipt(args: argparse.Namespace) -> int:
    from .receipt import verify_receipt

    artifact_path = Path(args.artifact).resolve()
    expected_signer = getattr(args, "expected_signer", None)
    expected_base = getattr(args, "expected_base", None)
    expected_head = getattr(args, "expected_head", None)
    expected_test_sha256 = getattr(args, "expected_test_sha256", None)
    expected_repo = getattr(args, "expected_repo", None)
    strict_signer = bool(getattr(args, "strict_signer", False))
    require_confined = bool(getattr(args, "require_confined", False))

    res = verify_receipt(
        artifact_path,
        expected_signer=expected_signer,
        expected_base=expected_base,
        expected_head=expected_head,
        expected_test_sha256=expected_test_sha256,
        expected_repo=expected_repo,
        strict_signer=strict_signer,
        require_confined=require_confined,
    )

    if res.schema_status == "VALID_LEGACY" and not getattr(args, "as_json", False):
        print(
            "LEGACY: this receipt predates strict validation; it proves integrity, not execution trust."
        )

    # Exit code mapping according to specification:
    # 0 ok
    # 2 signature invalid
    # 3 signer untrusted/unverified under --strict-signer (or expected_signer mismatch)
    # 4 schema invalid/unsupported
    # 5 semantic invalid
    # 6 provenance mismatch/unresolvable
    # 7 execution not confined under --require-confined
    exit_code = 0
    if not res.signature_valid:
        exit_code = 2
    elif res.schema_status in ("INVALID", "UNSUPPORTED"):
        exit_code = 4
    elif not res.semantic_valid:
        exit_code = 5
    elif res.provenance_status in ("MISMATCH", "UNRESOLVABLE"):
        exit_code = 6
    elif (
        (strict_signer and res.signer_status != "TRUSTED")
        or (expected_signer is not None and res.signer_status != "TRUSTED")
        or (res.signer_status in ("UNTRUSTED", "INVALID_FORMAT"))
    ):
        exit_code = 3
    elif require_confined and res.execution_trust != "CONFINED":
        exit_code = 7

    if getattr(args, "as_json", False):
        payload = {
            "valid": exit_code == 0,
            "signature_valid": res.signature_valid,
            "signer_status": res.signer_status,
            "schema_status": res.schema_status,
            "provenance_status": res.provenance_status,
            "execution_trust": res.execution_trust,
            "semantic_valid": res.semantic_valid,
            "reason": res.reason,
            "artifact": str(artifact_path),
            "expected_signer": expected_signer,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(f"jittest verify-receipt: {res.reason}")

    return exit_code


def _cmd_explain(args: argparse.Namespace) -> int:
    from .explain import explain_receipt, render_text

    info = explain_receipt(
        Path(args.artifact).resolve(),
        expected_signer=args.expected_signer,
        expected_base=args.expected_base,
        expected_head=args.expected_head,
        expected_test_sha256=args.expected_test_sha256,
        expected_repo=args.expected_repo,
        strict_signer=bool(args.strict_signer),
        require_confined=bool(args.require_confined),
    )
    if args.as_json:
        print(json.dumps(info, indent=2, sort_keys=True))
    else:
        print(render_text(info))
    return int(info["exit_code"])


def _cmd_export_interop(args: argparse.Namespace) -> int:
    from .interop import (
        InteropDependencyError,
        export_interop_receipt,
        export_public_key_spki_pem,
    )
    from .receipt import SigningKeyError

    try:
        envelope = export_interop_receipt(
            Path(args.artifact).resolve(),
            fmt=args.fmt,
            signing_key=args.signing_key,
            create_key=bool(args.create_key),
            expected_signer=args.expected_signer,
            expected_base=args.expected_base,
            expected_head=args.expected_head,
            expected_test_sha256=args.expected_test_sha256,
            expected_repo=args.expected_repo,
            strict_signer=bool(args.strict_signer),
            require_confined=bool(args.require_confined),
            server_attested=bool(args.server_attested),
            allow_legacy_supported=bool(args.allow_legacy_supported),
            replay_failed=bool(args.replay_failed),
            replay_evidence_sha256=args.replay_evidence_sha256,
            backend=args.backend,
        )
        if args.export_public_key:
            pub_out = Path(args.export_public_key)
            pub_out.parent.mkdir(parents=True, exist_ok=True)
            pub_out.write_bytes(
                export_public_key_spki_pem(args.signing_key, backend=args.backend)
            )
    except InteropDependencyError as exc:
        print(f"jittest export-interop: {exc}", file=sys.stderr)
        return 8
    except (OSError, ValueError, SigningKeyError) as exc:
        print(f"jittest export-interop: {exc}", file=sys.stderr)
        return 2

    rendered = json.dumps(envelope, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.buffer.write(rendered.encode("utf-8"))
        sys.stdout.buffer.flush()
    return 0


def _cmd_action(args: argparse.Namespace) -> int:
    from .action import run_action

    return run_action(repo_path=args.repo, pr_number=args.pr, sandbox_override=args.sandbox)


def main(argv: list[str] | None = None) -> int:
    try:
        return _dispatch(argv)
    except KeyboardInterrupt:
        # Verification records its interrupted census before re-raising. Handle
        # only the user-facing CLI boundary after its exception paths unwind.
        print("jittest: interrupted", file=sys.stderr)
        return 130


def _dispatch(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        return _cmd_run(args)
    if args.command == "verify":
        return _cmd_verify(args)
    if args.command == "verify-receipt":
        return _cmd_verify_receipt(args)
    if args.command == "action":
        return _cmd_action(args)
    if args.command == "explain":
        return _cmd_explain(args)
    if args.command == "export-interop":
        return _cmd_export_interop(args)
    if args.command == "oracles":
        return _cmd_oracles(args)
    if args.command == "stats":
        return _cmd_stats(args)
    if args.command == "export":
        return _cmd_export(args)
    if args.command == "outcome":
        return _cmd_outcome(args)
    if args.command == "doctor":
        return _cmd_doctor(args)
    print(__version__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
