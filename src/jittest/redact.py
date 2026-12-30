"""Defect 65: secrets must not reach reported output.

Environment isolation (Defect 62) stopped a generated test from reading the
runner's credentials. It does not stop a secret from reaching a pull-request
comment by a different route, and there are several:

- The repository under test has its own secrets. A candidate that imports the
  application triggers config loading, and a `.env` file, a settings object, or
  a connection string lands in the traceback.
- pytest prints local variables for the failing frame. A local named `token` is
  printed with its value.
- The application's own logging writes an Authorization header to stderr.

Every one of those ends up in `RunResult.tail`, which becomes
`Verdict.failure_excerpt`, which jittest quotes into a public comment. jittest
would be the thing that published the secret, on behalf of a repository that
was keeping it correctly.

Redaction is applied at the single choke point where captured output is turned
into an excerpt, so no future call site can forget it.

This is deliberately conservative in one direction: it prefers to mask
something harmless over leaking something real. A masked token still leaves the
surrounding traceback readable, so the reviewer loses almost nothing, whereas a
leaked token cannot be un-leaked. It is NOT a guarantee - a determined encoder
(base64, reversed strings, split across lines) defeats any regex. It removes
the accidental disclosures, which are the ones that actually happen.
"""
from __future__ import annotations

import re
from pathlib import Path

__all__ = ["redact", "redact_paths", "MASK", "USER_DIR_MASK"]

MASK = "[redacted by jittest]"
USER_DIR_MASK = "<USER_DIR>"

_WIN_USER_DIR = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:(?:/|\\\\|\\)(?:[Uu]sers|home)(?:/|\\\\|\\)[^/\\:\s\"'<>,;)\]?#&]+"
)
_POSIX_USER_DIR = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:/System/Volumes/Data)?/(?:home|[Uu]sers)/[^/\\:\s\"'<>,;)\]?#&]+"
)
_HTTP_URL_PATH_PREFIX = re.compile(r"https?://[^\s\"'<>?=&#]*$", re.IGNORECASE)

# Vendor-specific formats first. These are unambiguous: the prefix is issued by
# the vendor and means "this is a credential", so matching them is not a guess.
# No leading \b: a token pasted straight onto preceding text (log lines run
# together, truncated output, no separator) has no word boundary in front of
# it, and that is exactly when it would slip through.
_VENDOR = re.compile(
    r"""(?x)
    (
        nvapi-[A-Za-z0-9_\-]{20,}          # NVIDIA
      | sk-[A-Za-z0-9_\-]{20,}             # OpenAI and lookalikes
      | ghp_[A-Za-z0-9]{20,}               # GitHub personal access token
      | gho_[A-Za-z0-9]{20,}
      | ghs_[A-Za-z0-9]{20,}
      | ghu_[A-Za-z0-9]{20,}
      | github_pat_[A-Za-z0-9_]{20,}
      | xox[abposr]-[A-Za-z0-9\-]{10,}     # Slack
      | AKIA[0-9A-Z]{16}                   # AWS access key id
      | ASIA[0-9A-Z]{16}
      | AIza[0-9A-Za-z_\-]{30,}            # Google API key
      | ya29\.[0-9A-Za-z_\-]{20,}          # Google OAuth
      | eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}  # JWT
    )\b
    """
)

# PEM private key blocks. Masked whole rather than line by line, because a
# partial key is still a disclosure and the header alone is not useful.
_PEM = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)

# A credential-shaped NAME bound to a value. This is the shape that actually
# leaks: an env var assigning a database password, a JSON "token" field, a
# config line setting an api key. The examples are described, not written out,
# because a literal name=value in this comment is indistinguishable from a
# real credential to a secret scanner (GitGuardian flagged them - correctly).
# The name is kept so the reviewer can see WHAT was withheld; only the value
# is masked.
# Anchored + atomic + possessive so non-matching identifier runs scan in O(N)
# instead of backtracking quadratically inside _ASSIGNMENT. Requires Python 3.11+.
_NAME = (
    r"(?<![A-Za-z0-9_.\-])"
    r"(?>[A-Za-z0-9_.\-]*?"
    r"(?:API_?KEY|SECRET|PASSWORD|PASSWD|TOKEN|CREDENTIAL|PRIVATE_?KEY"
    r"|SESSION|COOKIE|AUTH|NVAPI|ACCESS_?KEY|CLIENT_?SECRET)"
    r"[A-Za-z0-9_.\-]*+)"
)

_MASK_ESC = re.escape(MASK)
_QUOTED_AUTH_MASK = re.compile(
    rf"^(?:Bearer|Basic|Token)\s+{_MASK_ESC}$",
    re.IGNORECASE,
)

# name=value / name: value, optionally quoted. Stops at the closing quote when
# quoted (handling backslash-escaped quotes inside), and otherwise stops at
# whitespace, closing brackets, or a comma/semicolon separator preceding
# whitespace, a quote, a closing bracket, or another key=value/key:value field.
_ASSIGNMENT = re.compile(
    rf"""(?xi)
    (?P<prefix>(?:(?P<open_q>["']){_NAME}(?P<close_q>(?P=open_q))?|{_NAME})\s*[:=]\s*)
    # Do not mask an existing unquoted mask. Without this, redact() is not
    # idempotent: the value pattern matches "[redacted" up to the first space
    # and rewrites it, leaving "[redacted by jittest] by jittest]". The excerpt
    # is truncated and re-quoted downstream, so this runs more than once.
    (?!{_MASK_ESC}(?:$|[\s,;)\]}}"'\n]))
    # `Authorization: Bearer <token>` is handled by _BEARER, which has already
    # masked the token. Matching here as well would mask the word "Bearer"
    # itself and destroy the one clue about what kind of auth failed.
    (?!(?:Bearer|Basic|Token)\b)
    (?P<value>
        (?P<dq>"(?:\\.|[^"\\\n])*+")
      | (?P<sq>'(?:\\.|[^'\\\n])*+')
      | (?:{_MASK_ESC})?[^\s,;)\]}}\n]++(?:[,;](?![\s"'\]\)}},;\n]|[A-Za-z0-9_.\-]+[:=](?![=]|$|[\s,;)\]}}"'\n]))[^\s,;)\]}}\n]++)*+
    )
    """
)

# `Authorization: Bearer <token>` and friends.
_BEARER = re.compile(r"(?i)\b(Bearer|Basic|Token)\s+([A-Za-z0-9_\-.=+/]{8,})")

# Connection strings: postgres://user:password@host. Only the password is
# masked; the host is usually the diagnostically useful part.
_URL_CREDS = re.compile(r"://([^:/@\s]+):([^@/\s]+)@")


def _has_unescaped_trailing_quote(value: str, quote: str) -> bool:
    if not value.endswith(quote) or value.startswith(quote):
        return False
    backslashes = 0
    idx = len(value) - 2
    while idx >= 0 and value[idx] == "\\":
        backslashes += 1
        idx -= 1
    return backslashes % 2 == 0


def _mask_assignment(match: re.Match[str]) -> str:
    prefix = match.group("prefix")
    dq = match.group("dq")
    sq = match.group("sq")
    if dq is not None or sq is not None:
        quoted = dq if dq is not None else sq
        assert quoted is not None
        quote = quoted[0]
        inner = quoted[1:-1]
        if inner == MASK or _QUOTED_AUTH_MASK.match(inner):
            return f"{prefix}{quoted}"
        return f"{prefix}{quote}{MASK}{quote}"
    value = match.group("value")
    open_q = match.group("open_q")
    close_q = match.group("close_q")
    if open_q and not close_q and _has_unescaped_trailing_quote(value, open_q):
        return f"{prefix}{MASK}{open_q}"
    return f"{prefix}{MASK}"


def redact(text: str) -> str:
    """Mask credential-shaped content in captured output.

    Order matters. PEM blocks are removed first because their base64 body would
    otherwise be chewed up by the narrower patterns and left partially visible.
    """
    if not text:
        return text

    out = _PEM.sub(MASK, text)
    out = _VENDOR.sub(MASK, out)
    out = _BEARER.sub(lambda m: f"{m.group(1)} {MASK}", out)
    out = _URL_CREDS.sub(lambda m: f"://{m.group(1)}:{MASK}@", out)
    out = _ASSIGNMENT.sub(_mask_assignment, out)
    return out


def _replace_non_http_url(match: re.Match[str]) -> str:
    if _HTTP_URL_PATH_PREFIX.search(match.string[:match.start()]):
        return match.group(0)
    return USER_DIR_MASK


def redact_paths(text: str) -> str:
    """Replace home-directory paths with <USER_DIR> without touching HTTP(S) URLs."""
    if not text:
        return text
    out = text
    try:
        home = str(Path.home())
    except (RuntimeError, OSError):
        home = ""
    if home and len(home) > 3:
        raw_variants = (
            home,
            home.replace("\\", "/"),
            home.replace("/", "\\"),
            home.replace("/", "\\").replace("\\", "\\\\"),
        )
        variants = sorted(
            (v for v in dict.fromkeys(raw_variants) if v),
            key=len,
            reverse=True,
        )
        for variant in variants:
            flags = re.IGNORECASE if re.match(r"^[A-Za-z]:[/\\]", variant) else 0
            pat = re.compile(
                r"(?<![A-Za-z0-9_.-])"
                + re.escape(variant)
                + r"(?=$|[/\\:\s\"'<>,;)\]?#&])",
                flags,
            )
            out = pat.sub(_replace_non_http_url, out)
    out = _WIN_USER_DIR.sub(_replace_non_http_url, out)
    out = _POSIX_USER_DIR.sub(_replace_non_http_url, out)
    return out
