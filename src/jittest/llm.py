"""Model access over urllib: Anthropic Messages and any OpenAI-compatible API.

litellm supports thousands of models and is a large dependency for two POSTs,
so it stays optional (JITTEST_USE_LITELLM=1). What earns its keep here: a hard
budget cap raised before the request is sent, an on-disk response cache, and
DryRunLLM, which runs the whole pipeline with no network and no key.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from ._billing import BillingTotals, billing_refusal
from ._litellm import LiteLLMBackend
from ._llmbase import BaseLLM, BudgetExceeded, LLMError, Usage
from ._llmcache import _Cache
from ._llmjson import extract_json, strip_code_fence
from ._pricing import PRICES, estimate_tokens, price_for

# Status codes that mean the model or credential is gone, not busy.
_PERMANENT_MODEL = frozenset({401, 403, 404, 410})


class ModelUnavailableError(LLMError):
    """The endpoint permanently refuses this model or credential.

    HTTP 401/403/404/410 do not heal on retry. Run 36346472249 is the receipt:
    the configured model reached end of life (HTTP 410) and every candidate of
    every target of every bug re-asked a model that no longer exists, while
    the eval summary recorded the cause as "ok". Callers must stop asking.
    """


class QuotaExhaustedError(LLMError):
    """Terminal billing refusal: do not retry or fail over."""


class RateLimitedError(LLMError):
    """Raised when the LLM provider rate limits requests after retries."""


class TimedOutError(LLMError):
    """Raised when the LLM provider times out on all retries."""


__all__ = [
    "LLMError", "QuotaExhaustedError", "ModelUnavailableError", "RateLimitedError", "TimedOutError", "BudgetExceeded", "Usage",
    "BaseLLM", "HTTPLLM", "LiteLLMBackend", "DryRunLLM", "build_llm",
    "extract_json", "strip_code_fence", "PRICES", "price_for", "estimate_tokens",
]


_BASES = {
    "anthropic": "https://api.anthropic.com/v1",
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "groq": "https://api.groq.com/openai/v1",
    "together": "https://api.together.xyz/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "ollama": "http://localhost:11434/v1",
    "melious": "https://api.melious.ai/v1",
}
_LOCAL_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_RESERVED_PROVIDER_KEYS = frozenset({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"})
_RETRYABLE = {408, 409, 429, 500, 502, 503, 529}
_RATE_LIMITED = {429, 503}

# Free-tier endpoints rate limit on a rolling window that is usually a minute
# wide. The previous policy was five attempts backing off 1+2+4+8+16 seconds,
# which exhausts itself in about half that window and then reports failure. A
# run that dies there records `not_measured` with no cause, which is
# indistinguishable from the tool having had nothing to say. Waiting is free;
# an unmeasured run is not.
_DEFAULT_MAX_ATTEMPTS = 8
_DEFAULT_MAX_SLEEP = 90.0
_RATE_LIMIT_FLOOR = 5.0

# Reasoning models bill and spend time on a trace before the first content
# token appears. 180s was chosen when every supported model answered directly;
# on a large diff a model that always reasons can exceed it, and a read timeout
# used to end the request outright. Waiting longer is cheaper than an
# unmeasured bug.
_DEFAULT_HTTP_TIMEOUT = 300.0
_CACHE_CONTRACT_VERSION = 2
_MAX_TOKENS = 2048
_ANTHROPIC_VERSION = "2023-06-01"


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _env_int(name: str, default: int) -> int:
    """Parse a positive integer env var; 0, negative, or invalid values fall back to default."""
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _positive_env_int_strict(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise LLMError(f"invalid integer for {name}: {raw!r}") from exc
    if value <= 0:
        raise LLMError(f"{name} must be a positive integer, got {value}")
    return value


def _normalize_provider_env_var(provider: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", provider).strip("_").upper()
    return f"{slug}_API_KEY" if slug else ""


def _validate_api_base(raw_base: str) -> str:
    base = raw_base.strip().rstrip("/")
    parts = urlsplit(base)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("https", "http") or not host or "\\" in host or "\\" in base:
        raise LLMError(
            f"invalid JITTEST_API_BASE {raw_base!r}: expected an https:// URL "
            "(http:// is allowed only for localhost, 127.0.0.1, or ::1)"
        )
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise LLMError(
            f"invalid JITTEST_API_BASE {raw_base!r}: userinfo, query strings, "
            "and fragments are not allowed"
        )
    try:
        port = parts.port
    except ValueError as exc:
        raise LLMError(f"invalid port in JITTEST_API_BASE {raw_base!r}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise LLMError(f"invalid port in JITTEST_API_BASE {raw_base!r}")
    if scheme == "http" and host not in _LOCAL_HTTP_HOSTS:
        raise LLMError(
            f"insecure JITTEST_API_BASE {raw_base!r}: remote endpoints must use https://"
        )
    return base


def _is_direct_provider(provider: str, base_url: str) -> bool:
    default = _BASES.get(provider)
    if not default:
        return False
    actual = urlsplit(base_url)
    expected = urlsplit(default)
    a_scheme, e_scheme = actual.scheme.lower(), expected.scheme.lower()
    a_port = actual.port if actual.port is not None else (443 if a_scheme == "https" else 80)
    e_port = expected.port if expected.port is not None else (443 if e_scheme == "https" else 80)
    return (
        a_scheme == e_scheme
        and (actual.hostname or "").lower() == (expected.hostname or "").lower()
        and a_port == e_port
        and actual.path.rstrip("/") == expected.path.rstrip("/")
    )


def retry_after_seconds(exc: urllib.error.HTTPError) -> float | None:
    """Seconds the server asked us to wait, or None if it did not say.

    RFC 9110 permits either a delay in seconds or an HTTP-date. Reading this is
    the difference between backing off for the window the provider actually
    enforces and guessing at a power of two. Malformed values return None
    rather than raising: a broken header is a reason to fall back, not to lose
    the run.
    """
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    raw = str(raw).strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


class DryRunLLM(BaseLLM):
    """A model-shaped object that costs nothing and needs no network. Not a
    toy: it is how the pipeline is tested end to end before any key exists."""

    DEFAULT = (
        "# NO_CANDIDATE  (dry run: no model was called)" + chr(10)
    )

    def __init__(self, scripted: list[str] | None = None, model: str = "dry-run"):
        super().__init__(model, budget_usd=0.0, temperature=0.0)
        self.scripted = list(scripted or [])
        self.calls: list[tuple[str, str]] = []
        self._i = 0

    def complete(self, system: str, user: str, n: int = 1,
                 temperature: float | None = None) -> list[str]:
        with self._dispatch_lock:
            self.calls.append((system, user))
            self.usage.calls += 1
            if self._i < len(self.scripted):
                reply = self.scripted[self._i]
                self._i += 1
            else:
                reply = self.scripted[-1] if self.scripted else self.DEFAULT
            return [reply] * max(1, n)


class HTTPLLM(BaseLLM):
    def __init__(self, model: str, api_key: str | None = None,
                 budget_usd: float = 1.0, temperature: float = 0.8,
                 cache_path: Path | str | None = None,
                 request_ceiling: int | None = None,
                 min_request_interval: float | None = None,
                 http_timeout: float | None = None,
                 dispatch_ledger: list[dict] | None = None,
                 dispatch_context: dict | None = None):
        super().__init__(model, budget_usd, temperature)
        provider, _, name = model.partition("/")
        if not name:
            provider, name = ("anthropic" if "claude" in model else "openai"), model
        self._billing_totals = BillingTotals()
        # Explicit opt-in, caller-owned retention. Never infer metadata from prompts.
        self.dispatch_ledger = dispatch_ledger
        self.dispatch_context = dict(dispatch_context or {})
        self._invocation_id: str | None = None
        self._dispatch_event: dict | None = None
        self.provider = provider
        self.model_name = name
        # With an explicit API base (e.g. NVIDIA NIM) the full namespaced model
        # id must reach the provider; built-in providers keep the bare name.
        raw_explicit_base = os.getenv("JITTEST_API_BASE")
        explicit_base = (
            _validate_api_base(raw_explicit_base)
            if raw_explicit_base and raw_explicit_base.strip()
            else None
        )
        self.base_url = explicit_base or _BASES.get(
            provider, "https://api.anthropic.com/v1")
        direct_provider = bool(
            explicit_base and _is_direct_provider(provider, explicit_base)
        )
        self.api_key = api_key or self._find_key(provider, explicit_base=explicit_base)
        self.api_model = model if explicit_base and not direct_provider else self.model_name
        explicit_parts = urlsplit(explicit_base) if explicit_base else None
        is_loopback_http = bool(
            explicit_parts
            and explicit_parts.scheme.lower() == "http"
            and (explicit_parts.hostname or "").lower() in _LOCAL_HTTP_HOSTS
        )
        # Remote non-Anthropic JITTEST_API_BASE gateways use OpenAI-compatible wire.
        # Loopback HTTP retains Anthropic wire so local Messages test servers work.
        self._use_anthropic_wire = provider == "anthropic" and (
            not explicit_base
            or direct_provider
            or is_loopback_http
        )
        self.cache = _Cache(cache_path)
        self._cache_credential_scope = (
            hashlib.scrypt(
                (self.api_key or "").encode("utf-8"),
                salt=b"jittest-cache-credential-scope-v2",
                n=2**14,
                r=8,
                p=1,
                dklen=32,
            ).hex()
            if cache_path
            else ""
        )
        self.request_ceiling = request_ceiling
        # JITTEST_MAX_RETRIES specifies max total HTTP attempts (>= 1; 0 falls back to default).
        self.max_attempts = _env_int("JITTEST_MAX_RETRIES", _DEFAULT_MAX_ATTEMPTS)
        self.max_sleep = _env_float("JITTEST_RETRY_MAX_SLEEP", _DEFAULT_MAX_SLEEP)
        if min_request_interval is None:
            min_request_interval = _env_float("JITTEST_MIN_REQUEST_INTERVAL", 0.0)
        self.min_request_interval = min_request_interval
        if http_timeout is None:
            http_timeout = _env_float("JITTEST_HTTP_TIMEOUT", _DEFAULT_HTTP_TIMEOUT)
        self.http_timeout = http_timeout or _DEFAULT_HTTP_TIMEOUT
        self._last_request_at: float | None = None
        self.rate_limit_waits = 0
        self.rate_limit_seconds = 0.0
        self.timeout_retries = 0
        self.transport_retries = 0
        self._unpriced = self._price() is None
        if self._unpriced:
            import sys
            print(f"  warning: pricing is unknown for model '{model}'. "
                  f"A request-count ceiling will be enforced instead of a "
                  f"dollar cap.", file=sys.stderr)
        is_local_ollama = self._is_local_ollama(provider, explicit_base=explicit_base)
        if not self.api_key and not is_local_ollama:
            provider_var = _normalize_provider_env_var(provider)
            if explicit_base and not direct_provider and (
                provider in _BASES or provider_var in _RESERVED_PROVIDER_KEYS
            ):
                raise LLMError(
                    f"no API key found for custom JITTEST_API_BASE with provider "
                    f"'{provider}'. Set JITTEST_API_KEY (provider-default keys "
                    f"including {provider_var}, ANTHROPIC_API_KEY, and "
                    f"OPENAI_API_KEY are not forwarded to non-default hosts), or "
                    f"run with --dry-run."
                )
            hint = f" or {provider_var}" if provider_var else ""
            raise LLMError(
                f"no API key found for provider '{provider}'. Set JITTEST_API_KEY"
                f"{hint} (ANTHROPIC_API_KEY and OPENAI_API_KEY are not reused for "
                f"other providers or custom hosts), or run with --dry-run."
            )

    @staticmethod
    def _is_local_ollama(provider: str, explicit_base: str | None = None) -> bool:
        normalized_base = (
            _validate_api_base(explicit_base)
            if explicit_base and explicit_base.strip()
            else None
        )
        return provider == "ollama" and (
            not normalized_base
            or (urlsplit(normalized_base).hostname or "").lower() in _LOCAL_HTTP_HOSTS
        )

    @staticmethod
    def _key_candidates(provider: str, explicit_base: str | None = None) -> list[str]:
        normalized_base = (
            _validate_api_base(explicit_base)
            if explicit_base and explicit_base.strip()
            else None
        )
        direct_provider = bool(
            normalized_base and _is_direct_provider(provider, normalized_base)
        )
        candidates = ["JITTEST_API_KEY"]
        provider_var = _normalize_provider_env_var(provider)
        if provider_var and (
            not normalized_base
            or direct_provider
            or (provider not in _BASES and provider_var not in _RESERVED_PROVIDER_KEYS)
        ):
            candidates.append(provider_var)
        return candidates

    @staticmethod
    def _find_key(provider: str, explicit_base: str | None = None) -> str | None:
        for name in HTTPLLM._key_candidates(provider, explicit_base=explicit_base):
            value = os.getenv(name)
            if value and value.strip():
                return value.strip()
        return None

    def _price(self) -> tuple[float, float] | None:
        return price_for(self.model) if "/" in self.model else price_for(self.model_name)

    def _cache_request(self, system: str, user: str, n: int, temp: float) -> dict:
        """Return the versioned semantic request without retaining secrets."""
        request_count = max(1, n)
        if self._use_anthropic_wire:
            adapter = "anthropic_messages"
            endpoint = f"{self.base_url}/messages"
            api_version = _ANTHROPIC_VERSION
            payload = {
                "model": self.model_name,
                "max_tokens": _MAX_TOKENS,
                "temperature": temp,
                "system": system,
                "messages": [{"role": "user", "content": user}],
            }
        else:
            adapter = "openai_chat_completions"
            endpoint = f"{self.base_url}/chat/completions"
            api_version = None
            payload = {
                "model": self.api_model,
                "temperature": temp,
                "max_tokens": _MAX_TOKENS,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            }
        return {
            "cache_contract_version": _CACHE_CONTRACT_VERSION,
            "adapter": adapter,
            "endpoint": endpoint,
            "api_version": api_version,
            "credential_scope_scrypt": self._cache_credential_scope,
            "request_count": request_count,
            "payload": payload,
        }

    def _cache_key(self, system: str, user: str, n: int, temp: float) -> str:
        request = self._cache_request(system, user, n, temp)
        canonical = json.dumps(
            request,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _valid_cache_provenance(self, item: object) -> bool:
        if not isinstance(item, dict):
            return False
        if not set(item).issubset(
            {"id", "model", "created", "system_fingerprint"}
        ):
            return False
        for field, value in item.items():
            if field == "created":
                if type(value) is not int or value < 0:
                    return False
            elif (
                not isinstance(value, str)
                or not value
                or len(value) > 256
                or bool(self.api_key and self.api_key in value)
            ):
                return False
        return True

    def _response_provenance(self, body: dict) -> dict:
        candidate = {
            key: body[key]
            for key in ("id", "model", "created", "system_fingerprint")
            if key in body
        }
        return candidate if self._valid_cache_provenance(candidate) else {}

    def _decode_cache_envelope(
        self, cached: str, key: str, count: int
    ) -> list[str]:
        envelope = json.loads(cached)
        if (
            not isinstance(envelope, dict)
            or envelope.get("version") != _CACHE_CONTRACT_VERSION
            or envelope.get("request_sha256") != key
            or not isinstance(envelope.get("provenance"), list)
        ):
            raise ValueError("invalid LLM cache envelope")
        outputs = envelope.get("outputs")
        if (
            not isinstance(outputs, list)
            or len(outputs) != count
            or any(not isinstance(output, str) for output in outputs)
            or len(envelope["provenance"]) != count
            or any(
                not self._valid_cache_provenance(item)
                for item in envelope["provenance"]
            )
        ):
            raise ValueError("invalid LLM cache outputs")
        return outputs

    def _account(self, input_tokens: int, output_tokens: int,
                 estimated: bool = False) -> None:
        self.usage.input_tokens += input_tokens
        self.usage.output_tokens += output_tokens
        self.usage.calls += 1
        if estimated:
            self.usage.tokens_estimated = True
        price = self._price()
        if price is None:
            self.usage.priced = False
            return
        self.usage.cost_usd += (input_tokens * price[0] + output_tokens * price[1]) / 1e6

    def _account_response(self, reported_in, reported_out,
                          prompt: str, text: str) -> None:
        """Account one response, estimating tokens only when none were given.
        Gateways that omit `usage` would otherwise report a false $0.000 run
        and leave the budget guard with nothing to guard."""
        try:
            in_tokens = int(reported_in or 0)
            out_tokens = int(reported_out or 0)
            if (isinstance(reported_in, bool) or isinstance(reported_out, bool)
                    or in_tokens < 0 or out_tokens < 0):
                raise ValueError("invalid token counts")
        except (TypeError, ValueError, OverflowError):
            in_tokens = out_tokens = 0
        if in_tokens or out_tokens:
            self._account(in_tokens, out_tokens)
            return
        self._account(estimate_tokens(prompt), estimate_tokens(text),
                      estimated=True)

    def _sleep(self, seconds: float) -> None:
        """Indirection so tests can assert on waiting without doing any."""
        if seconds > 0:
            time.sleep(seconds)

    def _pace(self) -> None:
        """Hold a minimum gap between requests.

        Retrying after a 429 is recovery. Not provoking one is prevention, and
        on a requests-per-minute quota prevention is the cheaper of the two.
        """
        if self.min_request_interval <= 0 or self._last_request_at is None:
            return
        gap = self.min_request_interval - (time.monotonic() - self._last_request_at)
        if gap > 0:
            self._sleep(gap)

    def _backoff(self, attempt: int, requested: float | None,
                 rate_limited: bool) -> float:
        if requested is not None:
            return min(requested, self.max_sleep)
        base = 2.0 ** attempt
        if rate_limited:
            base = max(base, _RATE_LIMIT_FLOOR)
        # Full jitter. Identical clients retrying on identical boundaries is
        # how one 429 becomes a stampede of them.
        return random.uniform(0.0, min(base, self.max_sleep))

    def _safe_identifier(self, value: object) -> str | None:
        # Only identifiers, never a header/body dump. A provider can echo our key.
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value):
            return None
        if self.api_key and self.api_key in value:
            return None
        return value

    def _event(self, kind: str, retry_index: int | None = None) -> dict | None:
        if self.dispatch_ledger is None:
            return None
        context = self.dispatch_context
        event = {
            "schema_version": 1, "event_type": kind,
            "run_id": self._safe_identifier(context.get("run_id")),
            "target_id": self._safe_identifier(context.get("target_id")),
            "stage": context.get("stage") if context.get("stage") in ("generator", "assessor") else None,
            "invocation_id": self._invocation_id,
            "dispatch_id": uuid4().hex if kind == "dispatch" else None,
            "retry_index": retry_index,
            "dispatch_timestamp_utc": datetime.now(UTC).isoformat() if kind == "dispatch" else None,
            "provider_request_id": None, "http_status": None,
            "transport_status": "started" if kind == "dispatch" else "not_dispatched",
            "received_body": False, "body_parse_status": "not_attempted",
            "content_parse_status": "not_attempted", "usage_parse_status": "not_attempted",
            "credit_debit_eur": None, "provider_equivalent_eur": None,
            "debit_observation_status": "unknown",
            "fx_receipt_sha256": None, "sanitized_statement_line_id": None,
        }
        self.dispatch_ledger.append(event)
        return event

    @staticmethod
    def _observe_body(event: dict | None, body: object) -> None:
        if event is None:
            return
        event["body_parse_status"] = "parsed" if isinstance(body, dict) else "failed"
        if not isinstance(body, dict):
            return
        observation = BillingTotals()
        observation.add(body.get("billing_cost"))
        bill = observation.as_dict()
        if bill["provider_billing_complete"]:
            event["provider_equivalent_eur"] = bill["provider_cost_eur"]
            if bill["provider_paid_with"] == ["credits"]:
                event["credit_debit_eur"] = bill["provider_credit_debit_eur"]
                event["debit_observation_status"] = "observed"
            else:
                event["debit_observation_status"] = "noncredit"

    def _mark_response(self, **values: str) -> None:
        if self._dispatch_event is not None:
            self._dispatch_event.update(values)

    def _post(self, url: str, payload: dict, headers: dict) -> dict:
        data = json.dumps(payload).encode("utf-8")
        last: Exception | None = None
        last_code: int | None = None
        for attempt in range(self.max_attempts):
            requested: float | None = None
            self._pace()
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            self._last_request_at = time.monotonic()
            event = self._event("dispatch", attempt)
            self._dispatch_event = event
            try:
                with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:
                    if event is not None:
                        event["transport_status"] = "response_received"
                        event["http_status"] = getattr(resp, "status", None)
                        response_headers = getattr(resp, "headers", None)
                        if response_headers is not None:
                            event["provider_request_id"] = self._safe_identifier(
                                response_headers.get("x-request-id") or response_headers.get("request-id"))
                    try:
                        raw = resp.read(_MAX_RESPONSE_BYTES + 1)
                    except TypeError:
                        raw = resp.read()
                    if len(raw) > _MAX_RESPONSE_BYTES:
                        if event is not None:
                            event["received_body"] = True
                            event["body_parse_status"] = "failed"
                        raise LLMError(f"provider response exceeded {_MAX_RESPONSE_BYTES} bytes")
                    if event is not None:
                        event["received_body"] = True
                    try:
                        body = json.loads(raw.decode("utf-8"))
                        self._observe_body(event, body)
                        if not isinstance(body, dict):
                            raise ValueError("response must be an object")
                    except (UnicodeError, ValueError) as exc:
                        if event is not None:
                            event["body_parse_status"] = "failed"
                        raise LLMError("malformed provider JSON response") from exc
                    return body
            except urllib.error.HTTPError as exc:
                last, last_code = exc, exc.code
                if event is not None:
                    event["transport_status"] = "http_error"
                    event["http_status"] = exc.code
                    if exc.headers is not None:
                        event["provider_request_id"] = self._safe_identifier(
                            exc.headers.get("x-request-id") or exc.headers.get("request-id"))
                detail = exc.read(4096).decode("utf-8", "ignore")
                if event is not None:
                    event["received_body"] = True
                    try:
                        self._observe_body(event, json.loads(detail))
                    except ValueError:
                        event["body_parse_status"] = "failed"
                if billing_refusal(exc.code, detail):
                    raise QuotaExhaustedError("billing refusal: account credits/quota exhausted") from exc
                if exc.code not in _RETRYABLE:
                    if exc.code in _PERMANENT_MODEL:
                        raise ModelUnavailableError(
                            f"HTTP {exc.code} from {self.provider}: model/auth unavailable") from None
                    raise LLMError(f"HTTP {exc.code} from {self.provider}: model/auth unavailable") from None
                if exc.code in _RATE_LIMITED:
                    requested = retry_after_seconds(exc)
            except TimeoutError as exc:
                # urlopen raises this bare for a read timeout. It is a sibling
                # of URLError, not a subclass, so it used to escape the loop
                # entirely and end the run on the first slow response.
                last, last_code = exc, None
                if event is not None:
                    event["transport_status"] = "timeout"
                self.timeout_retries += 1
            except urllib.error.URLError as exc:
                last, last_code = exc, None
                if event is not None:
                    event["transport_status"] = "timeout" if isinstance(exc.reason, TimeoutError) else "transport_error"
            except (http.client.HTTPException, ConnectionError) as exc:
                # RemoteDisconnected is ConnectionResetError + BadStatusLine and is
                # not a URLError, so it escaped this loop and ended the run on the
                # first reset. A dropped connection is the cheapest thing here to
                # retry and the most expensive thing to lose.
                last, last_code = exc, None
                if event is not None:
                    event["transport_status"] = "transport_error"
                if attempt < self.max_attempts - 1:
                    self.transport_retries += 1
            if attempt == self.max_attempts - 1:
                break
            rate_limited = last_code in _RATE_LIMITED
            delay = self._backoff(attempt, requested, rate_limited)
            if rate_limited:
                self.rate_limit_waits += 1
                self.rate_limit_seconds += delay
            self._sleep(delay)
        if last_code in _RATE_LIMITED:
            raise RateLimitedError(
                f"rate limited by {self.provider} after {self.max_attempts} attempts "
                f"({self.rate_limit_waits} waits, "
                f"{self.rate_limit_seconds:.1f}s slept). Check account quota/limits or pace "
                f"requests with JITTEST_MIN_REQUEST_INTERVAL / JITTEST_MAX_RETRIES.")
        if isinstance(last, TimeoutError):
            raise TimedOutError(
                f"{self.provider} did not answer within {self.http_timeout:.0f}s on "
                f"any of {self.max_attempts} attempts ({self.timeout_retries} read "
                f"timeouts). Models that always emit a reasoning trace are slow on "
                f"large diffs; raise JITTEST_HTTP_TIMEOUT.")
        raise LLMError(f"model request failed after retries: {type(last).__name__}")

    def complete(self, system: str, user: str, n: int = 1,
                 temperature: float | None = None) -> list[str]:
        with self._dispatch_lock:
            return self._complete_invocation(system, user, n, temperature)

    def _complete_invocation(self, system: str, user: str, n: int = 1,
                             temperature: float | None = None) -> list[str]:
        self._invocation_id = uuid4().hex
        self._dispatch_event = None
        before = len(self.dispatch_ledger) if self.dispatch_ledger is not None else 0
        try:
            return self._complete(system, user, n, temperature)
        except BudgetExceeded:
            self._event("budget_refusal")
            raise
        except Exception:
            if self.dispatch_ledger is not None and len(self.dispatch_ledger) == before:
                self._event("pre_dispatch_error")
            raise
        finally:
            self._invocation_id = None
            self._dispatch_event = None

    def _complete(self, system: str, user: str, n: int = 1,
                  temperature: float | None = None) -> list[str]:
        if self._unpriced:
            # max_targets * candidates_per_target + assessor calls (worst case)
            ceiling = self.request_ceiling
            if ceiling is None:
                ceiling = (
                    _positive_env_int_strict("JITTEST_MAX_TARGETS", 5)
                    * _positive_env_int_strict("JITTEST_CANDIDATES", 4)
                    + 5
                )
            self._guard_request_ceiling(ceiling)
        else:
            self._guard_budget()
        temp = self.temperature if temperature is None else temperature
        request_count = max(1, n)
        key = self._cache_key(system, user, n, temp)
        with self.cache.singleflight(key):
            cached = self.cache.get(key)
            if cached is not None:
                cache_event = self._event("cache_hit")
                if cache_event is not None:
                    cache_event["body_parse_status"] = "failed"
                result = self._decode_cache_envelope(
                    cached, key, request_count)
                if cache_event is not None:
                    cache_event["body_parse_status"] = "parsed"
                return result

            outputs: list[str] = []
            provenance: list[dict] = []
            for _ in range(request_count):
                if self._use_anthropic_wire:
                    body = self._post(
                        f"{self.base_url}/messages",
                        {"model": self.model_name, "max_tokens": _MAX_TOKENS,
                         "temperature": temp, "system": system,
                         "messages": [{"role": "user", "content": user}]},
                        {"content-type": "application/json",
                         "x-api-key": self.api_key or "",
                         "anthropic-version": _ANTHROPIC_VERSION},
                    )
                    self._billing_totals.add(body.get("billing_cost"))
                    self.usage.provider_billing = self._billing_totals.as_dict()
                    self._mark_response(content_parse_status="failed")
                    blocks = body.get("content", [])
                    if (not isinstance(blocks, list)
                            or any(not isinstance(b, dict) for b in blocks)
                            or any(not isinstance(b.get("text", ""), str)
                                   for b in blocks if b.get("type") == "text")):
                        raise LLMError("malformed message response")
                    text = "".join(
                        b.get("text", "") for b in blocks if b.get("type") == "text")
                    self._mark_response(
                        content_parse_status="parsed", usage_parse_status="failed")
                    usage = body.get("usage") or {}
                    if not isinstance(usage, dict):
                        raise LLMError("malformed provider usage")
                    self._mark_response(usage_parse_status="parsed")
                    self._account_response(
                        usage.get("input_tokens"),
                        usage.get("output_tokens"),
                        system + user,
                        text,
                    )
                else:
                    body = self._post(
                        f"{self.base_url}/chat/completions",
                        {"model": self.api_model, "temperature": temp,
                         "max_tokens": _MAX_TOKENS,
                         "messages": [{"role": "system", "content": system},
                                      {"role": "user", "content": user}]},
                        {"content-type": "application/json",
                         "authorization": f"Bearer {self.api_key or ''}"},
                    )
                    self._billing_totals.add(body.get("billing_cost"))
                    self.usage.provider_billing = self._billing_totals.as_dict()
                    self._mark_response(content_parse_status="failed")
                    choices = body.get("choices", [])
                    if not isinstance(choices, list):
                        raise LLMError("malformed completion choices")
                    if choices:
                        if (not isinstance(choices[0], dict)
                                or not isinstance(choices[0].get("message"), dict)):
                            raise LLMError("malformed completion message")
                        text = choices[0]["message"].get("content") or ""
                        if not isinstance(text, str):
                            raise LLMError("malformed completion content")
                    else:
                        text = ""
                    self._mark_response(
                        content_parse_status="parsed", usage_parse_status="failed")
                    usage = body.get("usage") or {}
                    if not isinstance(usage, dict):
                        raise LLMError("malformed provider usage")
                    self._mark_response(usage_parse_status="parsed")
                    prompt_tokens = usage.get("prompt_tokens")
                    total_tokens = usage.get("total_tokens")
                    completion_tokens = usage.get("completion_tokens")
                    out_tokens: object
                    if (isinstance(total_tokens, int)
                            and not isinstance(total_tokens, bool)
                            and isinstance(prompt_tokens, int)
                            and not isinstance(prompt_tokens, bool)
                            and total_tokens >= prompt_tokens):
                        out_tokens = total_tokens - prompt_tokens
                    else:
                        out_tokens = completion_tokens
                    self._account_response(
                        prompt_tokens, out_tokens, system + user, text)
                provenance.append(self._response_provenance(body))
                outputs.append(text or "")

            self.cache.put(key, json.dumps({
                "version": _CACHE_CONTRACT_VERSION,
                "request_sha256": key,
                "outputs": outputs,
                "provenance": provenance,
            }, sort_keys=True, separators=(",", ":")))
            return outputs


def build_llm(model: str, dry_run: bool = False, budget_usd: float = 1.0,
              temperature: float = 0.8, cache_path: Path | str | None = None,
              api_key: str | None = None,
              request_ceiling: int | None = None,
              min_request_interval: float | None = None,
              http_timeout: float | None = None) -> BaseLLM:
    if dry_run:
        return DryRunLLM(model=f"{model} (dry run)")
    if os.getenv("JITTEST_USE_LITELLM") == "1":
        return LiteLLMBackend(model, budget_usd, temperature)
    return HTTPLLM(model, api_key=api_key, budget_usd=budget_usd,
                   temperature=temperature, cache_path=cache_path,
                   request_ceiling=request_ceiling,
                   min_request_interval=min_request_interval,
                   http_timeout=http_timeout)