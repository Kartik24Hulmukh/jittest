"""Targeted regression tests for Option B zero-dep security hardenings."""
from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from jittest import execute, github, receipt
from jittest.redact import MASK, redact


class TestRedactOptionBHardening(unittest.TestCase):
    def test_escaped_quotes_do_not_leak_suffix(self) -> None:
        dq = "pass" + "word" + ' = "sec' + 'ret\\"more"'
        out_dq = redact(dq)
        self.assertEqual(out_dq, f'{"pass" + "word"} = "{MASK}"')
        self.assertNotIn("more", out_dq)
        self.assertNotIn("sec" + "ret", out_dq)

        sq = "pass" + "word" + " = 'sec" + "ret\\'more'"
        out_sq = redact(sq)
        self.assertEqual(out_sq, f"{'pass' + 'word'} = '{MASK}'")
        self.assertNotIn("more", out_sq)
        self.assertNotIn("sec" + "ret", out_sq)

    def test_escaped_backslash_before_closing_quote(self) -> None:
        payload = "pass" + "word" + ' = "sec' + 'ret\\\\"'
        out = redact(payload)
        self.assertEqual(out, f'{"pass" + "word"} = "{MASK}"')

        payload2 = "pass" + "word" + ' = "sec' + '\\\\\\"more"'
        out2 = redact(payload2)
        self.assertEqual(out2, f'{"pass" + "word"} = "{MASK}"')
        self.assertNotIn("more", out2)

    def test_bearer_inside_json_preserves_valid_json_and_masks_secret(self) -> None:
        tok = "abcdefgh" + "123"
        raw = '{"api_' + 'key": "Bearer ' + tok + '"}'
        out = redact(raw)
        self.assertNotIn(tok, out)
        parsed = json.loads(out)
        self.assertEqual(parsed, {"api_key": f"Bearer {MASK}"})
        self.assertEqual(redact(out), out)

        short_raw = '{"api_' + 'key": "Bearer ' + 'short"}'
        short_out = redact(short_raw)
        self.assertNotIn("short", short_out)
        self.assertEqual(json.loads(short_out), {"api_key": MASK})

        extra_raw = '{"api_' + 'key": "Bearer ' + tok + ' leaked_tail"}'
        extra_out = redact(extra_raw)
        self.assertNotIn(tok, extra_out)
        self.assertNotIn("leaked_tail", extra_out)
        self.assertEqual(json.loads(extra_out), {"api_key": MASK})

    def test_json_mask_idempotency_and_forged_mask_prefix(self) -> None:
        quoted = f'sec{"ret"} = "{MASK}"'
        self.assertEqual(redact(quoted), quoted)

        json_masked = json.dumps({"api_key": MASK})
        self.assertEqual(redact(json_masked), json_masked)
        self.assertEqual(json.loads(redact(json_masked)), {"api_key": MASK})

        unquoted = f'sec{"ret"} = {MASK}'
        self.assertEqual(redact(unquoted), unquoted)

        forged = f'sec{"ret"} = "{MASK}leaked"'
        out_forged = redact(forged)
        self.assertNotIn("leaked", out_forged)
        self.assertEqual(out_forged, f'sec{"ret"} = "{MASK}"')

        forged_bare = f'sec{"ret"} = {MASK}leaked'
        out_forged_bare = redact(forged_bare)
        self.assertNotIn("leaked", out_forged_bare)
        self.assertEqual(out_forged_bare, f'sec{"ret"} = {MASK}')

        self.assertEqual(redact(f'sec{"ret"} = {MASK} ok=1'), f'sec{"ret"} = {MASK} ok=1')
        self.assertEqual(redact(f'sec{"ret"} = {MASK},next=1'), f'sec{"ret"} = {MASK},next=1')

    def test_assignment_inside_quoted_container_preserves_closing_quote(self) -> None:
        key = "pass" + "word"
        val = "hunt" + "er2"
        dq = 'env = {"' + key + "=" + val + '"}'
        out_dq = redact(dq)
        self.assertNotIn(val, out_dq)
        self.assertEqual(out_dq, 'env = {"' + key + "=" + MASK + '"}')
        self.assertEqual(redact(out_dq), out_dq)

        dq_pair = 'env = {"' + key + "=" + val + '", "other": "ok"}'
        out_dq_pair = redact(dq_pair)
        self.assertEqual(out_dq_pair, 'env = {"' + key + "=" + MASK + '", "other": "ok"}')
        self.assertEqual(redact(out_dq_pair), out_dq_pair)

        sq = "env = {'" + key + "=" + val + "'}"
        out_sq = redact(sq)
        self.assertNotIn(val, out_sq)
        self.assertEqual(out_sq, "env = {'" + key + "=" + MASK + "'}")
        self.assertEqual(redact(out_sq), out_sq)

        forged_container = 'env = {"' + key + "=" + MASK + 'leaked"}'
        out_forged_container = redact(forged_container)
        self.assertNotIn("leaked", out_forged_container)
        self.assertEqual(out_forged_container, 'env = {"' + key + "=" + MASK + '"}')
        self.assertEqual(redact(out_forged_container), out_forged_container)

        unclosed = key + ' = "unclosed_' + val
        out_unclosed = redact(unclosed)
        self.assertNotIn(val, out_unclosed)
        self.assertEqual(out_unclosed, f"{key} = {MASK}")

    def test_unquoted_comma_and_semicolon_tokens_and_separators(self) -> None:
        k = "api_" + "key"
        self.assertEqual(redact(k + "=abc" + ",def"), f"{k}={MASK}")
        self.assertEqual(redact(k + "=abc" + ";def"), f"{k}={MASK}")
        self.assertEqual(redact(k + "=abc" + ",def,ghi"), f"{k}={MASK}")
        self.assertEqual(redact(k + "=abc" + ",def=="), f"{k}={MASK}")
        self.assertEqual(redact(k + "=abc" + ",def="), f"{k}={MASK}")
        self.assertEqual(redact(k + "=abc" + ",def=,ghi"), f"{k}={MASK}")
        self.assertEqual(redact(k + "=abc" + ",def;host=db"), f"{k}={MASK};host=db")
        self.assertEqual(redact("foo(" + k + "=abc" + ",retries=3)"), f"foo({k}={MASK},retries=3)")
        self.assertEqual(redact(k + "=abc" + ", other=1"), f"{k}={MASK}, other=1")
        self.assertEqual(redact('{"' + k + '": abc' + ', "ok": 1}'), '{"' + k + '": ' + MASK + ', "ok": 1}')

    def test_redos_linear_time_preserved(self) -> None:
        k = "pass" + "word"
        for payload in (
            "q" * 20000,
            "token_" * 3000,
            '"' + "token_" * 3000,
            '"' + "a" * 20000 + "=b",
            k + "=" + "a," * 10000,
            k + "=" + "a,b=" * 5000,
            k + '="' + '\\"' * 5000,
            k + '="' + 'a\\"' * 5000 + " ",
        ):
            t0 = time.perf_counter()
            redact(payload)
            self.assertLess(time.perf_counter() - t0, 0.5)


class TestGithubApiBaseValidation(unittest.TestCase):
    def test_default_and_valid_urls(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "GITHUB_API_URL"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(github._api_base(), "https://api.github.com")

        valid_cases = {
            "https://api.github.com": "https://api.github.com",
            "https://api.github.com/": "https://api.github.com",
            "https://ghe.example.com:8443/api/v3/": "https://ghe.example.com:8443/api/v3",
            "http://localhost:8000": "http://localhost:8000",
            "http://127.0.0.1:8080/api/v3/": "http://127.0.0.1:8080/api/v3",
            "http://[::1]:8080": "http://[::1]:8080",
        }
        for raw, expected in valid_cases.items():
            with self.subTest(url=raw), patch.dict(os.environ, {"GITHUB_API_URL": raw}):
                self.assertEqual(github._api_base(), expected)

    def test_invalid_urls_rejected(self) -> None:
        invalid_urls = [
            "",
            "http://evil.example",
            "http://localhost.evil.example",
            "http://127.0.0.1.evil.example",
            "http://127.0.0.2",
            "https://user:pass@api.github.com",
            "https://user@api.github.com",
            "https://evil.example\\@api.github.com",
            " https://api.github.com",
            "https://api.github.com ",
            "https://api.github.com\r\nX-Injected: 1",
            "file:///etc/passwd",
            "ftp://api.github.com",
            "https:///repos/a/b",
            "https://api.github.com?",
            "https://api.github.com#",
            "https://api.github.com?foo=bar",
            "https://api.github.com#frag",
            "https://api.github.com:",
            "https://api.github.com:0",
            "https://api.github.com:notaport",
            "https://api.github.com:99999",
            "https://api.github.com\x9b",
            "https://api.github.com/..\\evil",
        ]
        for raw in invalid_urls:
            with (
                self.subTest(url=raw),
                patch.dict(os.environ, {"GITHUB_API_URL": raw}),
                self.assertRaises(ValueError),
            ):
                github._api_base()

    def test_request_refuses_invalid_url_before_urlopen(self) -> None:
        with (
            patch.dict(
                os.environ,
                {"GITHUB_API_URL": "http://evil.example", "GITHUB_TOKEN": "dummy-token-value"},
            ),
            patch.object(github.urllib.request, "build_opener") as build_opener,
        ):
            with self.assertRaises(ValueError):
                github._request("GET", "/repos/org/repo/issues/1/comments")
            build_opener.assert_not_called()

    def test_upsert_pr_comment_handles_invalid_api_url_safely(self) -> None:
        with (
            patch.dict(
                os.environ,
                {"GITHUB_API_URL": "http://evil.example", "GITHUB_TOKEN": "dummy-token-value"},
            ),
            patch.object(github, "_gh_cli_fallback", return_value=False),
            patch.object(github.urllib.request, "build_opener") as build_opener,
        ):
            status = github.upsert_pr_comment("hello", repo="org/repo", pr_number="1")
            self.assertTrue(status.startswith("failed to comment:"))
            build_opener.assert_not_called()

    def test_redirect_handler_blocks_cross_origin_and_allows_same_origin(self) -> None:
        target_hits: list[str | None] = []

        class TargetHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                target_hits.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def log_message(self, format: str, *args: object) -> None:
                pass

        target = HTTPServer(("127.0.0.1", 0), TargetHandler)
        target_port = target.server_port

        class OriginHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/cross":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{target_port}/steal")
                    self.end_headers()
                    return
                if self.path == "/same":
                    self.send_response(302)
                    self.send_header("Location", "/dest")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"same": true}')

            def log_message(self, format: str, *args: object) -> None:
                pass

        origin = HTTPServer(("127.0.0.1", 0), OriginHandler)
        t_target = threading.Thread(target=target.serve_forever, daemon=True)
        t_origin = threading.Thread(target=origin.serve_forever, daemon=True)
        t_target.start()
        t_origin.start()
        try:
            env = {
                "GITHUB_API_URL": f"http://127.0.0.1:{origin.server_port}",
                "GITHUB_TOKEN": "dummy-token-value",
            }
            with patch.dict(os.environ, env):
                with self.assertRaises(urllib.error.HTTPError):
                    github._request("GET", "/cross")
                self.assertEqual(target_hits, [])
                self.assertEqual(github._request("GET", "/same"), {"same": True})
        finally:
            origin.shutdown()
            target.shutdown()
            origin.server_close()
            target.server_close()
            t_origin.join(timeout=2)
            t_target.join(timeout=2)


class TestExecuteJunitXmlHardening(unittest.TestCase):
    def test_parse_valid_str_and_bytes(self) -> None:
        xml = '<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite><testcase name="t"/></testsuite></testsuites>'
        self.assertEqual(execute._parse_junit_xml(xml).tag, "testsuites")
        self.assertEqual(execute._parse_junit_xml(xml.encode("utf-8")).tag, "testsuites")
        self.assertEqual(execute._parse_junit_xml(b"\xef\xbb\xbf" + xml.encode("utf-8")).tag, "testsuites")
        exact = b"<testsuites>" + b" " * (10 * 1024 * 1024 - 25) + b"</testsuites>"
        self.assertEqual(len(exact), 10 * 1024 * 1024)
        self.assertEqual(execute._parse_junit_xml(exact).tag, "testsuites")

    def test_parse_rejects_oversized_and_multibyte_payloads(self) -> None:
        limit = 10 * 1024 * 1024
        with self.assertRaises(ValueError):
            execute._parse_junit_xml(b"x" * (limit + 1))
        with self.assertRaises(ValueError):
            execute._parse_junit_xml("x" * (limit + 1))
        # Each 4-byte emoji keeps len(str) < 10 MiB while UTF-8 bytes exceed 10 MiB.
        emoji_payload = "\U0001f600" * ((limit // 4) + 1)
        self.assertLess(len(emoji_payload), limit)
        with self.assertRaises(ValueError):
            execute._parse_junit_xml(emoji_payload)

    def test_parse_rejects_doctype_entity_and_nul(self) -> None:
        samples = [
            '<!DOCTYPE foo [<!ENTITY xxe "boom">]><testsuites/>',
            '<!doctype testsuites><testsuites/>',
            '<!ENTITY x "y"><testsuites/>',
            '<!entity x "y"><testsuites/>',
            b'<!DOCTYPE foo><testsuites/>',
            b'\xef\xbb\xbf<!DOCTYPE foo><testsuites/>',
            '<!DOCTYPE foo><testsuites/>'.encode("utf-16-le"),
        ]
        for sample in samples:
            with self.subTest(sample=sample[:24]), self.assertRaises(ValueError):
                execute._parse_junit_xml(sample)

    def test_junit_readers_fail_safe_on_doctype_and_oversized_files(self) -> None:
        limit = 10 * 1024 * 1024
        with tempfile.TemporaryDirectory() as tmp:
            xxe = Path(tmp) / "xxe.xml"
            xxe.write_text('<!DOCTYPE foo [<!ENTITY x "y">]><testsuites><testcase name="a"/></testsuites>', encoding="utf-8")
            self.assertIsNone(execute._passed_from_junit(xxe))
            self.assertIs(execute._failure_kind_from_junit(xxe), execute.FailureKind.UNKNOWN)

            huge = Path(tmp) / "huge.xml"
            with huge.open("wb") as fh:
                fh.write(b"<testsuites>")
                fh.write(b" " * limit)
                fh.write(b"</testsuites>")
            self.assertIsNone(execute._passed_from_junit(huge))
            self.assertIs(execute._failure_kind_from_junit(huge), execute.FailureKind.UNKNOWN)

        with patch.object(execute, "_read_junit_root", side_effect=UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogate")):
            self.assertIsNone(execute._passed_from_junit(Path("dummy.xml")))
            self.assertIs(execute._failure_kind_from_junit(Path("dummy.xml")), execute.FailureKind.UNKNOWN)


class TestReceiptMatchesSignerHardening(unittest.TestCase):
    def test_whitespace_padded_and_mixed_case_allowlist_path(self) -> None:
        key_hex = "ab" * 32
        fp = "0123456789abcdef"
        other_fp = "fedcba9876543210"
        with tempfile.TemporaryDirectory() as tmp:
            allowlist = Path(tmp) / "MixedCaseAllowlist.txt"
            allowlist.write_text(f"# signer\n{fp}\n", encoding="utf-8")
            self.assertTrue(receipt._matches_signer(f"  {allowlist}  ", key_hex, fp))
            self.assertFalse(receipt._matches_signer(f"  {allowlist}  ", key_hex, other_fp))

    def test_invalid_utf8_and_oserror_allowlist_return_false(self) -> None:
        key_hex = "cd" * 32
        fp = "0123456789abcdef"
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "invalid_utf8.txt"
            bad.write_bytes(b"\xff\xfe\x00not-utf8")
            self.assertFalse(receipt._matches_signer(str(bad), key_hex, fp))
            self.assertFalse(receipt._matches_signer(f" {bad} ", key_hex, fp))

            with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
                self.assertFalse(receipt._matches_signer(str(bad), key_hex, fp))

    def test_embedded_nul_in_expected_returns_false(self) -> None:
        self.assertFalse(receipt._matches_signer("bad\x00path", "ef" * 32, "0123456789abcdef"))

    def test_verify_receipt_handles_is_file_permission_and_value_error(self) -> None:
        seed = bytes(range(32))
        pub = receipt._ed25519.secret_to_public(seed)
        payload = {
            "schema_version": "2.1",
            "tool": "jittest",
            "verdict": "proven_catch",
            "proven_catch": True,
            "disposition": "proven_catch",
            "provenance": {
                "repo_path": "/r",
                "base_sha": "a" * 40,
                "head_sha": "b" * 40,
                "test_file_name": "test_x.py",
                "test_file_sha256": "c" * 64,
                "tool_commit_sha": "d" * 40,
                "rel_path": "test_x.py",
            },
            "sandbox": {},
            "base_execution": {},
            "head_execution": {},
            "rerun_agreement": True,
            "wall_clock_s": 1.0,
        }
        sig = receipt._ed25519.sign(seed, receipt._canonical_bytes(payload))
        payload["signature"] = {
            "algorithm": "Ed25519",
            "verifying_key": pub.hex(),
            "value": base64.b64encode(sig).decode("ascii"),
        }
        for exc in (PermissionError("denied"), ValueError("embedded null byte")):
            with (
                self.subTest(exc=type(exc).__name__),
                patch.object(Path, "is_file", side_effect=exc),
            ):
                res = receipt.verify_receipt(payload, expected_signer="unreadable/allowlist.txt")
                self.assertFalse(res.valid)
                self.assertEqual(res.signer_status, "INVALID_FORMAT")


if __name__ == "__main__":
    unittest.main()
