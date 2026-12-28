"""Minimal GitHub client over urllib. No PyGithub, no gh CLI required.

One job: upsert a single PR comment so the bot never spams a thread. If no
token is present we say so and exit cleanly - a tool that hard fails when it
cannot comment is a tool that breaks other people's CI.
"""
from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.parse
import urllib.request

from .report import MARKER

__all__ = ["upsert_pr_comment", "detect_pr_number", "detect_repo", "pr_context", "fetch_pr_base_head"]

_DEFAULT_API = "https://api.github.com"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _effective_port(parsed: urllib.parse.SplitResult) -> int | None:
    if parsed.port is not None:
        return parsed.port
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def _api_base() -> str:
    """Read and validate GITHUB_API_URL before sending Authorization headers."""
    raw = os.getenv("GITHUB_API_URL", _DEFAULT_API)
    if not raw:
        raise ValueError("invalid GITHUB_API_URL: empty value")
    if any(ch.isspace() or ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in raw):
        raise ValueError("invalid GITHUB_API_URL: whitespace or control characters are not allowed")
    if "\\" in raw:
        raise ValueError("invalid GITHUB_API_URL: backslash is not allowed")
    if "?" in raw or "#" in raw:
        raise ValueError("invalid GITHUB_API_URL: query and fragment are not allowed")
    parsed = urllib.parse.urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise ValueError(f"invalid GITHUB_API_URL scheme: {parsed.scheme!r}")
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.netloc.endswith(":")
    ):
        raise ValueError("invalid GITHUB_API_URL: embedded credentials or empty port are not allowed")
    host = parsed.hostname
    if not host:
        raise ValueError("invalid GITHUB_API_URL: missing hostname")
    if scheme == "http" and host.lower() not in _LOOPBACK_HOSTS:
        raise ValueError("invalid GITHUB_API_URL: http scheme is only allowed for loopback hosts")
    if parsed.query or parsed.fragment:
        raise ValueError("invalid GITHUB_API_URL: query and fragment are not allowed")
    if parsed.port == 0:
        raise ValueError("invalid GITHUB_API_URL: port 0 is not allowed")
    return raw.rstrip("/")


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse cross-origin or downgraded redirects so Bearer tokens never leak."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        src = urllib.parse.urlsplit(req.full_url)
        dst = urllib.parse.urlsplit(redirected.full_url)
        try:
            same_port = _effective_port(dst) == _effective_port(src)
        except ValueError:
            same_port = False
        if (
            dst.scheme.lower() != src.scheme.lower()
            or (dst.hostname or "").lower() != (src.hostname or "").lower()
            or not same_port
            or dst.username is not None
            or dst.password is not None
            or "@" in dst.netloc
        ):
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                "refusing cross-origin redirect with authorization header",
                headers,
                fp,
            )
        return redirected


def _token() -> str | None:
    return os.getenv("JITTEST_GITHUB_TOKEN") or os.getenv("GITHUB_TOKEN")


def _request(method: str, path: str, payload: dict | None = None):
    token = _token()
    if not token:
        raise RuntimeError("no GITHUB_TOKEN in environment")
    base = _api_base()
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"{base}{path}", data=data, method=method,
        headers={
            "authorization": f"Bearer {token}",
            "accept": "application/vnd.github+json",
            "content-type": "application/json",
            "user-agent": "jittest",
            "x-github-api-version": "2022-11-28",
        },
    )
    opener = urllib.request.build_opener(_SameOriginRedirectHandler())
    with opener.open(req, timeout=30) as resp:
        body = resp.read().decode("utf-8")
    return json.loads(body) if body else {}


def detect_repo() -> str | None:
    return os.getenv("GITHUB_REPOSITORY")


def detect_pr_number() -> str | None:
    if os.getenv("JITTEST_PR_NUMBER"):
        return os.environ["JITTEST_PR_NUMBER"]
    parts = os.getenv("GITHUB_REF", "").split("/")   # refs/pull/123/merge
    if len(parts) > 2 and parts[1] == "pull":
        return parts[2]
    event_path = os.getenv("GITHUB_EVENT_PATH")
    if event_path and os.path.exists(event_path):
        try:
            with open(event_path, encoding="utf-8") as fh:
                number = json.load(fh).get("pull_request", {}).get("number")
            return str(number) if number else None
        except (OSError, ValueError):
            return None
    return None


def pr_context() -> tuple[str, str]:
    """Title and body of the current PR, from the Actions event payload."""
    title = os.getenv("JITTEST_PR_TITLE", "")
    body = os.getenv("JITTEST_PR_BODY", "")
    if title or body:
        return title, body
    event_path = os.getenv("GITHUB_EVENT_PATH")
    if event_path and os.path.exists(event_path):
        try:
            with open(event_path, encoding="utf-8") as fh:
                pr = json.load(fh).get("pull_request", {})
            return pr.get("title") or "", pr.get("body") or ""
        except (OSError, ValueError):
            pass
    return "", ""


def _gh_cli_fallback(body: str) -> bool:
    number = detect_pr_number()
    if not number:
        return False
    for extra in (["--edit-last"], []):
        # The `gh` binary may be absent entirely (FileNotFoundError), not
        # executable (PermissionError), or hang against a wedged API. None of
        # those may escape: this function is a FALLBACK, and a fallback that
        # raises is worse than no fallback at all.
        try:
            res = subprocess.run(
                ["gh", "pr", "comment", number, *extra, "--body", body],
                capture_output=True, text=True, errors="replace", timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if res.returncode == 0:
            return True
    return False


def upsert_pr_comment(body: str, repo: str | None = None,
                      pr_number: str | None = None) -> str:
    """Create or edit the single jittest comment. Returns a status string."""
    if not body.strip():
        return "skipped: nothing proven, so nothing said"

    repo = repo or detect_repo()
    pr_number = pr_number or detect_pr_number()
    if not repo or not pr_number:
        return "skipped: not running on a pull request"

    if not _token():
        if _gh_cli_fallback(body):
            return "posted via gh CLI"
        return "skipped: no GITHUB_TOKEN and gh CLI unavailable"

    try:
        comments = _request(
            "GET", f"/repos/{repo}/issues/{pr_number}/comments?per_page=100")
        existing = None
        if isinstance(comments, list):
            for c in comments:
                if MARKER in (c.get("body") or ""):
                    existing = c["id"]
                    break
        if existing:
            _request("PATCH", f"/repos/{repo}/issues/comments/{existing}", {"body": body})
            return f"updated comment {existing}"
        _request("POST", f"/repos/{repo}/issues/{pr_number}/comments", {"body": body})
        return "posted new comment"
    except (urllib.error.HTTPError, urllib.error.URLError, RuntimeError,
            OSError, KeyError, TypeError, ValueError) as exc:
        if _gh_cli_fallback(body):
            return "posted via gh CLI after API error"
        return f"failed to comment: {exc}"


def fetch_pr_base_head(repo: str, pr_number: int | str) -> tuple[str, str]:
    """Fetch base and head SHAs for a given GitHub PR number.

    Returns (base_sha, head_sha).
    """
    repo = repo.strip()
    pr_number = str(pr_number).strip()

    if _token():
        try:
            pr_data = _request("GET", f"/repos/{repo}/pulls/{pr_number}")
            base_sha = pr_data.get("base", {}).get("sha", "")
            head_sha = pr_data.get("head", {}).get("sha", "")
            if base_sha and head_sha:
                return base_sha, head_sha
        except Exception:
            pass

    # Fallback to gh CLI
    try:
        res = subprocess.run(
            ["gh", "pr", "view", pr_number, "--repo", repo, "--json", "baseRefOid,headRefOid"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        )
        if res.returncode == 0:
            data = json.loads(res.stdout)
            base_sha = data.get("baseRefOid", "")
            head_sha = data.get("headRefOid", "")
            if base_sha and head_sha:
                return base_sha, head_sha
    except Exception:
        pass

    raise RuntimeError(f"Could not resolve base/head SHAs for PR #{pr_number} in repo {repo}")

