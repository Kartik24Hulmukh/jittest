# Permanent Backup: `ga73-smoke` Run `37543348859` (Saved Before `2027-01-04` Expiry)

- **Source run:** `https://github.com/Kartik24Hulmukh/jittest/actions/runs/37543348859` (`main` @ `39e07bf33d6efed8842a9723c34c665ed4641926`)
- **Artifact expiry:** `2027-01-04T22:53:03Z` — archived in-repo here (`docs/evidence/ga73-smoke-20261006/`).
- **Environment:** Docker-isolated, network-denied (`sandbox.isolated: true`, `network_denied: true`), `0` timeouts, `0` rate limits, `0` `head_uncollectable`.

## Key Numbers (`ga73-measurements.json`)
- **Bug arm (`25/25` measured, `completion_rate = 1.0`):** **`catch_rate = 0.68` (`17/25` caught)**, **`reported_rate = 48%` (`12/25` surfaced)**, `21` catching candidates, `oracle_yield = 0.488`, `mean_cost_usd = $0.003`, `mean_seconds = 55.7 s`.
- **Click FP arm (`40` attempted, `29` analysed, `11` unmeasured: `7` `below_risk_threshold` at `0.35`, `4` `no_targets_after_ranking`, `completion_rate = 0.725`):**
  - `12` PRs produced **`16` candidate-level `catching` dispositions** (pass-on-base / fail-on-head).
  - Assessor suppressed **`15 / 16` (`11 / 12` PRs) as `intended_change`** (confidence `0.70–0.95`).
  - **`1` surfaced PR report (`prs_with_a_report: 1`):**
    - **Row 15:** `pallets/click` `dbf4d14c → bc36cd1a`, `src/click/utils.py::echo`, `$0.0042` (`€0.00361266`).
    - **Claim:** Refactoring `echo()` to a `match` statement removed `out = out or ""` before appending `"\n"`/`b"\n"`. As a result, `utils.echo(b"", file=io.StringIO(), nl=True)` and `utils.echo(bytearray(), file=io.StringIO(), nl=True)` now raise `TypeError: string argument expected, got 'bytes'` instead of writing `"\n"`.
    - **Verified adjudication (`2026-12-21 IST`) — `intended_change` (assessor false positive; `0` real regressions in the `1` surfaced report):**
      - Originating change: **`pallets/click#3493`** (*"Handle empty bytes in echo"*, commit `4d3db84b`, merged `2026-05-21T22:46:00Z`), explicitly fixing **`pallets/click#3487`** (*"Echoing empty bytes or bytearray raises TypeError"* on `io.BytesIO()`).
      - Verified unchanged through Click **`8.4.1`** (`2026-05-22`), **`8.5.1`** (`2026-11-06`), and `main` (`656c391b`, `src/click/utils.py` tip `b55b5e23`, `2026-12-10`). `tests/test_utils.py::test_echo_custom_file` (Click `8.4.1`) / `tests/test_utils/test_echo.py::test_echo_custom_file` (Click `8.5.1` and `main`) explicitly asserts `b = BytesIO(); click.echo(b"", b); assert b.getvalue() == b"\n"`.
      - Nuance: removing `out = out or ""` intentionally stopped coercing falsy `b""`/`bytearray()` to `str` `""`, fixing binary streams (`BytesIO`) while making `echo(b"", io.StringIO(), nl=True)` raise `TypeError` just like `echo(b"x", io.StringIO(), nl=True)` already did.
      - Remaining work for a formal FPR table: blindly human-label the other `11` PRs (all suppressed by the assessor as `intended_change`).

## All 12 PRs Containing the 16 `catching` Candidates
| Row | `base` | `head` | Reported? | Candidates (`symbol`, `assessor_verdict`, `conf`) |
| :-: | :--- | :--- | :-: | :--- |
| 0 | `8dd4d60e` | `8a4ce842` | 0 | `_interpret_color` (`intended_change`, 0.85), `style` (`intended_change`, 0.90) |
| 6 | `6ec99f89` | `fe3ad76e` | 0 | `_readline_prompt` (`intended_change`, 0.85) |
| 8 | `679a7a0e` | `240603f2` | 0 | `Argument.make_metavar` (`intended_change`, 0.90) |
| 10 | `4fc0e90e` | `8a1b1a33` | 0 | `Option` (`intended_change`, 0.70) |
| 12 | `6a141c36` | `1a994adb` | 0 | `Group.__init__` (`intended_change`, 0.85), `Option.__init__` (`intended_change`, 0.70), `HelpFormatter.write_dl` (`intended_change`, 0.80) |
| 13 | `3a40e43e` | `6a141c36` | 0 | `_readline_prompt` (`intended_change`, 0.70), `echo` (`intended_change`, 0.75) |
| **15** | **`dbf4d14c`** | **`bc36cd1a`** | **1** | **`echo` (`real_regression`, 0.85)** |
| 20 | `d959898d` | `7c99ebe2` | 0 | `TextWrapper` (`intended_change`, 0.95) |
| 27 | `c8da1fcc` | `b03f211e` | 0 | `Option.__init__` (`intended_change`, 0.90) |
| 32 | `c7e1ba84` | `4a352253` | 0 | `Context` (`intended_change`, 0.75) |
| 33 | `76552ff1` | `c7e1ba84` | 0 | `ParameterSource` (`intended_change`, 0.95) |
| 37 | `32010b9e` | `89af4ae2` | 0 | `CliRunner.isolation` (`intended_change`, 0.85) |
