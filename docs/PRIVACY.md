# Privacy and Telemetry

JitTest has **no phone-home telemetry**. Nothing leaves the machine that runs it
unless you configure a model provider, in which case the prompt built from
the diff and source context is sent to that provider. (`src/jittest/redact.py`
masks credential-shaped text in captured failure excerpts and error logs, not
in outbound LLM prompts.)

## What `--telemetry-json` writes

`jittest run --telemetry-json <path>` appends one JSON object per model request
to a **local file you name**. Fields: model, prompt/completion token counts,
price estimate, cache hit, wall clock. No source code, no diff text, no
hostnames, no user names. You can delete the file at any time; nothing reads it
except `jittest stats`.

### Observability fields (Phase 2, task 27)

Each telemetry line additionally carries, all local, all additive:

| key | may contain | never contains |
|---|---|---|
| `refusal_code` | a code from `docs/ERRORS.md` (e.g. `dependency_bearing`) or `""` | free text from the candidate |
| `sandbox_backend` | `docker`, `podman`, `bubblewrap` or `none` - what actually ran | a claim of isolation that did not happen |
| `sandbox_image_digest` | the digest the local engine reported for the image, or `""` (unknown here) | a digest jittest did not observe itself |
| `wall_clock_s` | the oracle wall clock for that candidate, seconds | anything else |

The report adds `wall_clock_s` and `phases` (`run_total_s`, `oracle_s`). None of these fields is transmitted anywhere; `--telemetry-json` writes to the path you name and nothing else. Candidate source text stays on local disk under `.jittest/candidates/` and is referenced only by SHA-256.

## What a receipt contains

A receipt (`docs/SCHEMA.md`, `schemas/receipt-2.1.schema.json`) carries:

| Field | Contains | Does not contain |
|---|---|---|
| `provenance.repo_path` | a display path; `<USER_DIR>` replaces home directories (`/home/<user>`, `/Users/<user>`, `C:/Users/<user>`, `C:\Users\<user>`) | your username |
| `provenance.repo_canonical` | `github.com/org/repo` or `local:<hash>` | remote credentials |
| `*_execution.environment` | environment metadata with home-directory paths redacted via `redact_paths()` | your home path |
| `attempt_census.candidates[].artifact` | output path with home-directory paths redacted via `redact_paths()` | your home path |
| `*_execution.stdout_sha256` | a digest of test output | the output itself |
| `provenance.test_file_sha256` | a digest of the candidate test | the candidate source |
| `sandbox.*` | backend name, image reference, isolation flags | container IDs |
| `signature.verifying_key` | the public half of the signing key | the private key |

`src/jittest/redact.py` provides two focused helpers: `redact()` masks
credential-shaped text in captured failure excerpts (`RunResult.tail`) and
execution error records, and `redact_paths()` replaces Linux, macOS, and
Windows user home directories (including JSON-escaped Windows paths) with
`<USER_DIR>` in `repo_path`, `base_execution.environment` /
`head_execution.environment`, `inventory_note`, `verification_phases`
(including `readiness` and `output_guard`), `refusal.message` /
`refusal.details`, `attempt_census.candidates[].artifact`, and receipt
`error` strings before signing. Non-home absolute paths (such as
`/workspace/repo`) and HTTP(S) URLs (such as
`https://github.com/users/octocat`) are left intact; review receipts before
publishing if internal directory names outside your home directory are
sensitive.

## Keys

The Ed25519 signing key lives in `~/.jittest/verify_ed25519.pem` (mode 0600 on
POSIX) or wherever `JITTEST_SIGNING_KEY_PATH` (or `--signing-key`) points. It
is never written into a receipt, a log, or telemetry. See `docs/KEYS.md`.

## Model providers

When `JITTEST_API_KEY` or the normalized `{PROVIDER}_API_KEY` for the selected
provider (for example `Z_AI_API_KEY` for `z-ai/*`, `ANTHROPIC_API_KEY` only for
direct Anthropic hosts, `OPENAI_API_KEY` only for direct OpenAI hosts) is set,
the prompt (diff hunks plus source context; review sensitive repos before
enabling LLM generation) goes to that provider under their terms. `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` are never forwarded to other
providers or custom `JITTEST_API_BASE` hosts.
`--dry-run`, `jittest oracles`, and `jittest verify` need no key and make no
model network calls.
