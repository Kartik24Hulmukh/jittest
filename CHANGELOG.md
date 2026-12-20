# Changelog

## Unreleased - harden/jittest-v1-launch (2026-09-19)

### perf
- `proc.run_bounded` waits on `Popen.wait(timeout=)` instead of a 20 ms `poll()`/`time.sleep` loop; child exit wakes the caller immediately and `src/` no longer carries a polling sleep.

### test
- `scripts/persona_swarm_100x.py`: deterministic 100-persona human swarm (20 behaviour kinds: impatient refresh, curl HEAD, POST/OPTIONS, typo/unicode/double-slash routes, garbage bytes, slowloris, RST dropouts, oversized headers, HTTP/1.0, pipelining, conflicting readiness writers, trace bursts, malformed scripts, hard timeouts) at 100x concurrency with a JSON benchmark artefact (P50/P95/P99, throughput, RSS floor/ceiling, recovery, panics).
- `tests/test_persona_swarm_100x.py`: CI-sized swarm, fixed-seed determinism, frozen artefact check, Hypothesis property over erratic probe payloads, `run_bounded` recovery < 200 ms.

### docs
- `repos.md`: open-source catalog with the integration log; `docs/PREMORTEM-2026-09-19.md`; `docs/evidence/persona-swarm-20260919.json`.

## Unreleased

- Public verify and Action preplanning now honor maintainer BASE runtime-image
  pins. Public verify refuses malformed/unpinned image references before
  provisioning. Missing/unreadable BASE configuration never trusts a HEAD pin;
  operator environment fallback remains supported. Non-table TOML configuration
  is handled without crashing the loader. Target image inventory and full
  dependency compatibility remain release blockers (issue #198).

## 0.4.2 - 2026-12-21

### Packaging & Attribution
- Set package author metadata to `Kartik Hulmukh` (name-only, no email) in
  `pyproject.toml` and `CITATION.cff` (with ORCID
  `https://orcid.org/0009-0005-8991-2245`).
- Bumped version declarations to `0.4.2` across `pyproject.toml`,
  `src/jittest/__init__.py`, `CITATION.cff`, and `CHANGELOG.md`.

### Evidence
- Archived the expiring `ga73-smoke` run `37543348859` artifacts
  (`2026-10-06`, expiring `2027-01-04`) under
  `docs/evidence/ga73-smoke-20261006/` along with `README_ADJUDICATION.md`
  (adjudicating surfaced Click FP-arm Row 15 `dbf4d14c → bc36cd1a` as
  `intended_change` — `pallets/click#3493` / `#3487`, preserved through
  Click `8.5.1`).

### Notes
- Cutting `v0.4.2` from `main` ships all commits merged after `v0.4.1`
  (`ef08ddbc`), including both the items in the `## Unreleased` sections
  above (`proc.run_bounded`, persona swarm harness/tests/docs, and BASE
  runtime-image pins from `#198`, closed `2026-09-19`) and other post-`v0.4.1`
  changes on `main` (e.g., per-phase boundaries `#196`, path containment `#197`,
  BASE pin wiring `#200`, `jittest.prod` observability `#201`, Option C
  inventory verification `#220`/`#221`, Melious router `#231`, build identity
  and provenance `#232`/`#233`, exact-byte release approval and attempt census
  `4f7bc4a`/`0ebba47`, and subsequent hardening/eval commits).
- `docs/release-artifacts.json` and `docs/RELEASE-ARTIFACTS.md` remain pinned
  to the currently published `0.4.1` record until `v0.4.2` is uploaded to PyPI
  and verified by `scripts/check_published_bytes.py`.

## 0.4.1 - 2026-09-13

### Integrity re-release (supersedes the yanked 0.4.0 artifact)

- **Why 0.4.1 exists**: the `jittest==0.4.0` wheel on PyPI was built by a
  release workflow whose test gate was masked by `|| true`; it reports
  `__version__ == "0.3.5"` and predates the output-boundary hardening below.
  0.4.1 is the first release cut from a `main` whose full cross-platform
  matrix is a *required* merge gate (see "Process"). See `YANK-REASONS.md`.
- **Output trust boundary hardened** (PR #189, code commit
  `e7d28f7140af6c74685f17f11ad02d2b84751fbb`, merge
  `3ec9aa0e966d18e3a707f51805a3fda22986cb46`): root symlinks are inspected
  before path resolution; evidence walks fail closed on entry/byte budget
  overflow instead of silently truncating; hardlinks, FIFOs and other
  non-regular files are refused; protected-tree snapshots stream hashes with
  `hashlib.file_digest` (reproducible benchmark `scripts/bench_outputguard.py`:
  ~20x lower peak traced allocation, identical digests).
- **Two-phase provisioning made deterministic** (PR #186, merge
  `e3b73972ba61473cdbbe29b4a4a2bb521a9f48a7`): ownership-scoped container
  contexts destroy every acquired container on any failure path; typed
  refusals; image digests re-inspected immediately before phase 2 (TOCTOU
  guard); editable/VCS/`file://` requirement vectors rejected before any
  container exists; bounded memory on manifest construction.
- **CI action pins bumped** (dependabot PR #187, merge
  `3dc9a0451e0fd6d5d2d367a5357335c6430d9efa`): checkout, setup-python,
  upload-artifact, codeql-action.
- **Anti-fabrication lint kept honest** (PR #190, merge
  `3421b4b55ef553716331557f9279221f19bcf050`): a report cited a pre-rebase
  SHA that was unreachable after #189 was rebased; the lint caught it on
  `main`, and the report now cites reachable commits only.

### Process

- Two PRs were merged on 2026-09-13 while their test matrices were still red,
  because only the late-materialising `ci` aggregate context was required.
  Branch protection on `main` now requires all nine `test (os, py)` matrix
  cells plus `lint`, `version-drift` and `build`, and `enforce_admins` is
  enabled so token holders cannot bypass a red matrix.

### Not changed

- No new features. The CLI, receipt schema 2.1, exit codes and the Action
  contract are identical to the intended 0.4.0 tree.

## 0.4.0 - 2026-09-12

### Production hardening wave (fail-closed release gates)

- **Release gate is fail-closed again**: removed `|| true` from the release
  workflow test step; a failing suite can never again be silently published
  (this is what manufactured the green-looking v0.4.0 build with version drift).
- **Version drift fixed everywhere**: `pyproject.toml`, `src/jittest/__init__.py`,
  `CHANGELOG.md` and `CITATION.cff` now agree at 0.4.0; the published
  `jittest==0.4.0` artifact reporting `__version__ == "0.3.5"` is the defect
  this release corrects. Yank 0.4.0 on PyPI (see YANK-REASONS.md) and consume
  0.4.1+.
- **P0 gates** (handoff 2026-09-12): two-phase provisioning (`provision.py`),
  deterministic readiness (`readiness.py`), output trust boundary
  (`outputguard.py`), receipt integrity schema (`integrity.py`), registry
  RepoDigests verification (`registry.py`) - all fail-closed, all tested.
- **Wave-100x stress & chaos batteries**: `tests/test_stress_100x.py`
  (200-400x parallel determinism, refusal storms, digest drift, integrity,
  output-guard) and `tests/test_chaos_resilience.py` (engine explosions at
  every seam, adversarial requirement vectors, mixed honest/evil storms).

## Unreleased

- **`python -m jittest`** (new `src/jittest/__main__.py`): the module entrypoint now works from a checkout (`PYTHONPATH=src`) and from environments whose scripts directory is not on `PATH`; it shares `cli.main`, so exit codes and refusal semantics are identical to the console script. Covered by `tests/test_module_entrypoint.py`.
- **Repo-wide lint gate**: `ruff check` in CI now also covers `scripts/`, `eval/`, `run_acceptance_verification.py` and `run_v02_gate.py`. Fixed the 11 findings this surfaced: unused imports (`sys`, `os`, `VerdictClass`, `git_env`), two unclosed manifest file handles (`inspect_control_diffs.py`, `inspect_manifest_rows.py`), an unclosed patch temp file in `scripts/run_instance.py`, and two simplifications.
- **Observability without telemetry (task 27)**: every `--telemetry-json` line now carries `refusal_code`, `sandbox_backend`, `sandbox_image_digest` and `wall_clock_s`; the report carries `wall_clock_s` and `phases` (`run_total_s`, `oracle_s`). Additive only, local only, never candidate source (`docs/PRIVACY.md`).
- **Option C runtime-image selection layer (tasks 18-23)**: `[tool.jittest.runtime].image` / `JITTEST_RUNTIME_IMAGE` is now honoured. Rule 1 (`sandbox.validate_image_ref`): unpinned refs are refused as `image_digest_required` and ignored, never run as a tag. Rule 2 (`sandbox.load_runtime_image`): the *base branch* pyproject wins; a head-branch edit is reported and ignored. `plan()` selects the pinned image on docker/podman and records the locally observed `image_digest` (empty = unknown, never trusted). With a pinned image on a container engine, `env.provision_environment` no longer refuses dependency-bearing projects (`provisioning: option_c_trusted_image`, zero host installs); without one the honest `dependency_bearing` refusal stands.
- **CI `option-c-proof` workflow**: builds `docker/pilot-requests` and runs `scripts/prove_option_c.py` on a real docker daemon, uploading the D9 record as an artifact. First run on PR #179 produced `"status": "RUN", "passed": true` (`docs/evidence/option-c-proof-D9-2026-09-09.json`): the first dependency-bearing candidate executed on a real daemon inside the pinned image with network denied. End-to-end `jittest verify` of a third-party dependency-bearing repo via `[tool.jittest.runtime]` remains the next proof.
- **CI fix**: `test_get_trust_context_unknown_when_absent` cleared `GITHUB_EVENT_PATH` but not `GITHUB_EVENT_NAME`, so on a real `push` runner it saw `internal`; this single failure had turned the `ci` check red on `main` across all nine matrix cells since #176.
- **`jittest explain <receipt>`** (new): plain-language rendering of the verdict and the five verification facts with a hint per exit code; `--json` is a stable contract (`explain_version: 1`). `docs/ERRORS.md` is the exit-code table.
- **`schemas/receipt-2.1.schema.json`** (new): published JSON Schema (draft 2020-12) for receipts; `tests/test_receipt_json_schema.py` asserts it agrees with `receipt.py` and that the negative corpus fails it.
- **`jittest doctor`** now reports the sandbox backend honestly (`sandbox: NONE ... WILL REFUSE`) instead of staying silent on unconfined machines.
- **CI `isolation-canaries`** job: executes network/escape/control canaries inside the docker sandbox on every run and fails, never skips, when no backend is usable.
- **CI `version-drift`** job (`scripts/check_version_drift.py`): 4-way version agreement. It immediately caught `CITATION.cff` at `0.1.0`; fixed to `0.3.5`.
- **Option C plumbing**: `docker/pilot-requests/Dockerfile` (pinned pytest/requests/Flask runtime) and `scripts/prove_option_c.py`, which records `NOT_RUN` unless a real daemon executed the dependency-bearing candidate. D9 stays OPEN until that record says `RUN`.
- `docs/PRIVACY.md`, `docs/INTEGRATIONS.md` added.

## 0.3.5 - 2026-08-21

### Verification State Machine — Reproduction Direction

- **Reproduction Direction Support (`jittest.verify`, `jittest.execute`)**:
  - Split the base-failure arm in verification state machine to recognize bugfix and TDD reproduction tests.
  - `base FAIL + head PASS` -> `VerdictClass.REPRODUCTION_CATCH` / `Disposition.REPRODUCTION_CATCH` (`proven_catch = True`, exit `0`).
  - `base FAIL + head FAIL` -> Remains `BASE_REPRODUCTION_FAILED` / `INCONCLUSIVE` (or `REFUTED` latent failure), exit `1`.
- **Anti-Fabrication Guards for Reproduction Catches**:
  - **Guard (a)**: Requires `base_failure_kind == "assertion"`. Import, collection, and syntax errors remain `base_uncollectable` (verdict: `inconclusive`, exit `1`).
  - **Guard (b)**: `PASS_TO_PASS` guard verifies that unmodified existing tests (or test runner assertion probes) execute and pass on both base and head commits to rule out broken test environments.
  - **Guard (c)**: Auditable payload explicitly records `base_failure_kind` (`assertion` | `error` | `timeout` | `collection` | `none`).
- **Comprehensive Fixture Test Suite (`tests/test_seven_fixtures.py`)**:
  - Committed all 7 core verification fixtures and native C-extension dependency provisioning tests to CI matrix.

## 0.3.4 - 2026-08-20

### Security & Trust Boundaries

- **BREAKING: `verify-receipt` exits 3 when `--expected-signer` is omitted**:
  - Verification now strictly differentiates between cryptographic integrity and signer identity.
  - When `--expected-signer` is omitted, `jittest verify-receipt` outputs `SIGNATURE_VALID · SIGNER_UNVERIFIED` and exits with non-zero exit code `3` (integrity only, not authenticity).
  - To assert authenticity and exit `0`, callers must explicitly supply `--expected-signer` with the project's public key hex, 16-character fingerprint prefix (`4059d799af91096f`), or an allowlist file.

- **R1: Expected-Signer Verification (`jittest.receipt`, `jittest.cli`)**:
  - `verify_receipt` and `jittest verify-receipt` now accept `--expected-signer` (verifying key hex, 16-character SHA-256 fingerprint prefix, or path to allowlist file).
  - Explicit three-state verification semantics and exit codes:
    - `SIGNATURE_VALID · SIGNER_TRUSTED` -> Exit `0`
    - `SIGNATURE_VALID · SIGNER_UNTRUSTED` -> Exit `3` (attacker-chosen verifying key rejected)
    - `SIGNATURE_VALID · SIGNER_UNVERIFIED` (when `--expected-signer` is omitted) -> Exit `3` (signals integrity only, not authenticity)
    - `SIGNATURE_INVALID` -> Exit `2`
  - Published official verifying key fingerprint `4059d799af91096f` in [`docs/KEYS.md`](docs/KEYS.md).

- **R2: Isolated Composite Action Installation (`action.yml`)**:
  - Installs jittest directly from `${{ github.action_path }}` into a dedicated isolated virtual environment under `${RUNNER_TEMP}/jittest-action-venv`.
  - Removed global `pip install cryptography pytest` and consumer-polluting editable installs.
  - Added end-to-end consumer test matrix job `consumer-action-e2e`.

- **R3: Honest Sandbox Mode & Fail-Closed Isolation (`action.yml`, `jittest.action`, `jittest.verify`)**:
  - Threaded real `sandbox_mode` parameter across action orchestrator and verification engine.
  - `sandbox_mode=required` fails closed with explicit refusal when isolation backends are unavailable.
  - Untrusted fork PRs and unresolvable context automatically enforce `required` sandbox mode.

- **R4: Honest Exit Policies (`jittest.action`, `action.yml`)**:
  - Replaced tautological exit with explicit policy options: `advisory` (default, exits 0 with visible `::warning::` annotations on refusals), `strict` (exits 1 on any non-`proven_catch`), and `block-on-refusal` (exits 1 on environment, setup, sandbox, or collection refusals).

- **C1 & C2: Claim & Citation Repairs**:
  - Stripped unjustified claims and reframed citations in documentation and metadata.

## 0.3.3 - 2026-08-17

### Security — receipts were forgeable in the default install

A default `pip install jittest` has no third-party packages, because jittest declares
zero dependencies. In that configuration 0.3.2 and earlier signed evidence with
HMAC-SHA256 using a key derived as
`sha256(str(key_path) + b"jittest_fallback_seed")`. That value is computable from
published source plus a documented default path, so **any third party could mint a
receipt asserting `proven_catch`**. Verification also recomputed the key locally
instead of using the key carried in the receipt.

Three consequences, each reproduced against the published 0.3.2 wheel:

- **Forgeable receipts.** An honest `non_discriminating` receipt was rewritten to
  `proven_catch: true`, re-signed with the derived key, and `jittest verify-receipt`
  reported `[VALID] signature_valid`.
- **Receipts did not cross machines.** A receipt produced without `cryptography`
  failed on a machine that had it, with a `TypeError` rather than an honest invalid.
- **Published evidence was unverifiable by normal installs.** `jittest verify-receipt`
  on jittest's own committed Ed25519 evidence returned
  `UNVERIFIABLE: cryptography package required`.

If you have receipts produced by 0.3.2 or earlier in a zero-dependency environment,
treat them as unsigned and regenerate them with 0.3.3.

### Fixed

- Vendored the RFC 8032 reference Ed25519 implementation as `jittest._ed25519`.
  Ed25519 is now the only signing mode, in every install. `dependencies` stays empty.
- `cryptography`, when present, is a speed optimisation only, and produces
  byte-identical signatures (Ed25519 is deterministic).
- `signature.public_key` renamed to `signature.verifying_key`. A symmetric secret must
  never be labelled a public key. The old field name is still accepted when verifying,
  so previously published receipts continue to verify.
- `verify-receipt` reports the algorithm it checked, never raises on an unrecognised
  algorithm, and rejects legacy HMAC receipts with a stated reason.
- `--signing-key` is honoured, written with `0600` permissions, or refused with a
  stated reason and a non-zero exit. It was previously ignored in the default install,
  and the resulting receipt failed jittest's own verifier.
- A sandbox that silently degrades to no isolation now warns on stderr, not only inside
  the artifact.
- `verify-receipt --help` no longer claims a hash-chain that default artifacts do not
  carry.
- Six `ruff` findings in `src/jittest/env.py`, which had kept the `ci` workflow red on
  `main`. Behaviour preserving.

### Added

- `tests/test_cross_env_receipt_verification.py` — 16 tests asserting the product
  promise as an executable oracle: a receipt produced in an environment without
  `cryptography` must verify in an environment with it, and vice versa. Includes
  RFC 8032 test vectors 1 and 2, byte-equality between both signing backends,
  forgery rejection, tamper detection, and legacy field compatibility.

Test suite: 712 passing.

## 0.3.2 - 2026-08-14

### Documentation & Reproducibility
- 0.3.2 — documentation and reproducibility patch; no behavior change.

## 0.3.1 - 2026-08-13

### Production Hardening & Infrastructure
- **Action Security Hardening**: Workflow actions were reviewed and hardened. (Correction, 0.3.3: the original wording claimed every third-party action was pinned to a 40-character commit SHA. That was not accurate at the time of writing — `softprops/action-gh-release@v2` and the `actions/*` set remained tag-pinned. SHA pinning is tracked as follow-up work.) Workflows include `concurrency` cancellation groups and job `timeout-minutes`.
- **Parallel Test File Verification**: `src/jittest/action.py` executes parallel verification across multiple changed test files using `concurrent.futures.ThreadPoolExecutor`.
- **Operations & Security Contracts**: Added `.github/CODEOWNERS`, documented Verdict JSON Schema 2.0 stability contract in [`docs/SCHEMA.md`](docs/SCHEMA.md), and added evidence recomputation instructions in [`docs/evidence/README.md`](docs/evidence/README.md).
- **Usage & Floating Tag Standard**: Standardized usage instructions to `uses: Kartik24Hulmukh/jittest@v0.3.1` (or `@v0`) and configured automatic floating `v0` major tag updates.

## 0.3.0 - 2026-08-12

### Added
- **`jittest/verify-action` GitHub Action (`action.yml`)**: A composite GitHub Action for continuous integration PR verification. Automatically extracts modified test files from PR diffs, executes paired base/head verification, and upserts a single GitHub PR summary comment with verdict tables.
- **Fork PR Sandboxing Policy**: PRs from external forks automatically enforce `sandbox_mode=required` (container/docker namespace isolation) to protect CI runners from untrusted code execution.
- **Four-Quadrant Evidence Artifacts (`docs/evidence/quadrants/`)**: Published 4 signed evidence JSON artifacts covering all verdict states: `proven_catch`, `refuted`, `non_discriminating`, and `inconclusive`.
- **Public Cryptographic Keys Guide (`docs/KEYS.md`)**: Published official project Ed25519 public key (`74545a9c15ce0602720de6f2e0a03fb95399aed8085291f62490874a1bb9a130`), Python verification script, and offline receipt verification documentation.
- **Subprocess Provenance Resolution**: Extended `verify.py` tool provenance to capture `tool_commit_sha`, `tool_branch` (`git rev-parse --abbrev-ref HEAD`), `tool_dirty` (`git status --porcelain`), and `tool_tree_sha` via subprocess execution.

## 0.2.1 - 2026-08-11

### Added & Fixed
- **Loud Environment Provisioning & Preflight Checks**: Removed silent exception suppression during `pip install`. Detailed stdout/stderr tails are logged and raised as `EnvSetupError` (yielding status `ENV_SETUP_FAILED`), preventing environment build failures from masquerading as test verdicts. Virtual environments now undergo strict preflight verification (`python -c "import <pkg>"` and `python -m pytest --version`).
- **Automatic Test Dependency Discovery**: In addition to standard `requirements.txt` and `setup.py`, environment provisioning now parses and installs `requirements-dev.txt`, `requirements/*.txt`, and `pyproject.toml` test/dev extra dependencies (`.[dev,test,tests]`).
- **Receipt Verification Honesty**: In `receipt.py`, Ed25519 signature verification without the `cryptography` package now honestly returns `(False, "UNVERIFIABLE: cryptography package required to verify Ed25519 signature")` instead of claiming valid signature. HMAC-SHA256 signature fallback is strictly documented as integrity-only with zero third-party authenticity guarantees.
- **Benchmark Gate & Fixture Isolation**: Added `--ignore=tests/fixtures` to `tool.pytest.ini_options.addopts` in `pyproject.toml` to keep benchmark gate fixtures isolated from unit test runs. Verified 5/5 hard gate profiles (`bug_flask_01` .. `bug_flask_05`) yielding `proven_catch=true` on Linux/WSL2 environments.
- **v0.2.0 Tag Realignment**: Tag `v0.2.0` realigned to release commit.

### Security
- **Model-written candidate code now executes inside a real confinement boundary.** `src/jittest/sandbox.py` plans isolation per run: podman, then docker, then bubblewrap, with `--network none`, a read-only root filesystem, capabilities dropped, `no-new-privileges`, and pid and memory ceilings; the package root is mounted read-only at `/opt/jittest`. Three modes: `auto`, `required`, `off`; the chosen plan is recorded in the report's `sandbox` block. (#56)
- **`auto` never pulls an image mid-run**, falling back to bubblewrap when the image is absent locally; `required` still accepts the pull. (Defect 73, #56)

### Fixed
- **Isolation failures no longer manufacture verdicts** - `diff_status: "sandbox_unavailable"` with zero findings and zero model requests instead of raising or spending money. (#56)
- **Runs that analysed nothing are named** - `diff_status: "all_targets_ignored"` / `"below_risk_threshold"` replace a report byte-identical to a clean pull request. (#56)
- **The container could not import jittest** - the package root is mounted read-only and container `PYTHONPATH` points there. (Defect 72, #56)
- **A test that purged `sys.modules` without restoring it poisoned later isolation stubs.** (Defect 74, #56)
- **Unpriced models reported a false $0.000 cost.** Every response is now accounted, with `priced: false` and labelled estimates in JSON instead of a bare zero; `JITTEST_MODEL_PRICE='<in>,<out>'` restores the dollar cap. (P-4, #57)
- **The unpriced fallback ceiling now follows resolved config rather than raw environment guesses.** `build_llm()` takes an explicit request ceiling passed by the CLI and both eval harnesses. Covered by `tests/test_request_ceiling.py`. (#62)

### Added
- Action inputs `sandbox` and `model-price`; `.env.example` and `docs/QUICKSTART.md` document sandbox modes, the NVIDIA-compatible endpoint and explicit model pricing. (#62)
- `CODE_OF_CONDUCT.md` (Contributor Covenant 2.1), `.github/ISSUE_TEMPLATE/` bug and feature forms, and `examples/seeded_regression_demo.py` - a one-command end-to-end demo that builds a seeded regression in a throwaway git repository and runs the full pipeline against it with `--dry-run`; its README states plainly that a stub model yields no candidates, so the oracle does not execute without a key. (#65)
- `tests/test_sandbox.py`, `tests/test_sandbox_image_policy.py`, `tests/test_nothing_analysed.py` (#56), `tests/test_cost_accounting.py` (#57), `tests/test_request_ceiling.py` (#62).
- `JITTEST_SANDBOX` (`auto`/`required`/`off`), `JITTEST_SANDBOX_BACKEND`, `JITTEST_SANDBOX_IMAGE` configuration. (#56)

### Changed (internal, no API change)
- `llm.py` decomposed into `_pricing.py`, `_llmjson.py`, `_llmbase.py`, `_llmcache.py`, `_litellm.py`; `pipeline.py` decomposed into `results.py` and `_pipeline_helpers.py`. Public names re-exported from their original modules. (#57)

### Verified in this release
- 385 offline tests green on two host shapes (with and without a container engine).
- PRs #56, #57, #62 and #65 each landed 18/18 checks. PR #62's lint failure was diagnosed by bisecting CI itself with two throwaway probe pull requests - the violation was I001 (ruff isort order-by-type) on the new regression test's import - and fixed in the source. No rule disabled, no `noqa`, no probe merged.

### Still not fixed
- **No measured catch rate, false-positive rate, or priced cost per pull request exists yet** - the eval workflow is `workflow_dispatch`-only and requires one human click plus a funded key.
- **The false-positive screening harness exists but is not wired into CI** - the prepared `eval.yml` changes cannot be pushed by this automation identity (the platform returns 403 for `.github/workflows/`). Needs one human commit or a permission grant.
- **Container isolation has never run against a real Docker daemon in CI.**
- **The assessor's corrected specification has still never fired on a real bug.**

## 0.2.4 - 2026-07-29

### Security
- **Generated tests no longer inherit the runner's environment.** The child environment is now built from an explicit allowlist, runner credentials are withheld, and an exfiltrator fixture proves the canary does not survive. (#45)
- **Reported failure excerpts are redacted** through `jittest.redact.redact()` after truncation. (#48)

### Fixed
- **A git failure and an empty diff were the same outcome.** `git_diff` now raises `GitError` when every revision spec fails, versus `diff_status: "empty"` for a true empty diff. (#46)
- **The eval harness could not hear `diff_status`.** `classify()` returns a distinct `git_failed` status; the headline `catch_rate` is computed over *eligible* bugs with `catch_rate_all_attempted` beside it.
- **A pytest-style candidate silently became "no tests" on a repository without pytest** - a fixture error is now `EXIT_FAILED`. (#50)
- **`/proc/does-not-exist` is writable on Windows** - `_unwritable_path()` now selects a platform-appropriate path.

### Added
- **A vendored pytest shim** so jittest can run pytest-style tests on repositories without pytest: `fixture`, `mark`, `param`, `approx`, `raises`, `MonkeyPatch`, `importorskip`, function and module scope fixtures, parametrisation, `conftest.py` discovery, and the builtins `tmp_path`, `tmp_path_factory`, `monkeypatch`, `capsys`. (#50)
- `tests/test_minirunner_fixtures.py` and `tests/test_minirunner_fixtures_e2e.py`. (#50)
- `.github/PULL_REQUEST_TEMPLATE.md`. (#51)
- `src/jittest/redact.py` and `tests/test_redaction.py` (18 tests).
- `tests/test_git_failures.py` (14 tests, #46) and `tests/test_eval_git_denominator.py` (14 tests).
- Candidate environment isolation with exfiltrator tests (`tests/test_isolation.py`). (#45)
- Typed candidate dispositions and per-run provenance and completeness records. (#40, #41, #42)

### Verified in this release
- 269 offline tests green before this release's additions, no network required.
- PR #50 landed at 18 of 18 checks; PRs #46 and #48 each landed 18/18 including GitGuardian.
- Four ruff violations on the mini-runner branch were located by bisecting CI itself; every one fixed in the source, no rule disabled, no `noqa`, no probe merged.

### Still not fixed
- **Candidates still share the filesystem, network, and user account with the runner** - the environment allowlist is not a sandbox. (Resolved in Unreleased via #56.)
- No measured catch rate, false-positive rate, or priced cost per pull request exists yet.
- **The assessor's corrected specification has still never fired on a real bug.**

## 0.2.3 - 2026-07-27

### Fixed
- **`git_diff` returned nothing, successfully, whenever head was an ancestor of base** - the three-dot diff is legitimately empty there; the fix falls through to the two-dot spec. This had made every BugsInPy evaluation run see zero changed files while reporting success.
- **The eval harness decided whether a bug had been measured from a stopwatch** - measurement is now defined by whether a model request was issued.
- **`BugResult.seconds` was never assigned on the success path**; `res.caught` was assigned to a non-field attribute; a duplicate local import of `load_config` shadowed the outer one.

### Added
- `Report.model_requests` serialised in `Report.as_dict()`, plus `model_requests` per eval result and `model_requests_total` in the summary.
- `eval/assert_measured.py` and a workflow step that runs it - an evaluation run can no longer report success without measuring anything.
- `tests/test_measurement.py` (12 tests).

## 0.2.2 - 2026-07-27

### Security
- **Safety gate bypasses closed (16 of 22 adversarial payloads accepted before this change).** Added `BANNED_IMPORT_NAMES`, `BANNED_DUNDERS`, builtin-alias detection, constant-string-only `getattr`/`setattr`/`delattr`, and rejection of write-mode `open()` on a constant path.
- **Diff paths can no longer escape the repository** via `diff.is_safe_repo_path`.

### Fixed
- **Config validation** with a per-field range table; rejections and clamps recorded on `cfg.notes`.
- **Git-quoted diff paths** (filenames with spaces) are now unescaped instead of dropped.
- **Version drift** between `pyproject.toml` and `jittest.__version__` pinned by a test.

## 0.2.1 — 2026-07-26

### Fixed
- pytest parity via `pythonpath = ["src"]` in `[tool.pytest.ini_options]`.
- `Outcome` restored to `StrEnum` with 4 regression tests.
- Canonical Apache-2.0 licence; GitHub now detects `spdx_id: Apache-2.0`.
- Ruff compliance: 7 errors fixed, no per-file-ignores, no noqa.

## [Unreleased]

### Fixed
- `provision_environment` Option C (`option_c_trusted_image`) no longer reports
  `resolved_versions: []` for a pinned trusted runtime image it never probed.
  It now reports `resolved_versions: None`, `inventory_probed: False`, and an
  `inventory_note` bound to the image digest, propagated into the signed
  receipt. Closes GA blocker #198 item 2. Readiness fail-closed behavior for
  declared-but-unverified dependencies is unchanged and now has a direct
  regression test.

## [0.2.0] - 2026-07-25

### Changed - the zero-dependency rewrite
- **`dependencies = []`.** Own diff parser, `urllib` model access, stdlib `tomllib` config, `argparse` CLI. litellm stays opt-in via `jittest[litellm]`.

### Added
- `_minirunner` stdlib test runner; worktree reuse; flakiness reruns; `jittest doctor`; human outcome labels plus `jittest outcome` and anonymised `jittest export`; static safety gate; response cache; budget cap before a request is sent; `--dry-run`.

## [0.1.0] - 2026-07-25

- First scaffold: diff parsing, risk targeting, generator prompts, differential oracle, assessor, SQLite ledger, GitHub Action, docs and evaluation harness.

All notable changes to this project are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning: [SemVer](https://semver.org/spec/v2.0.0.html).
