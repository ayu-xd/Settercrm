"""Single-call Groq client with provider cooldowns returned to the inbox worker."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any

import requests

from integrations.observability import event_fingerprint, log_event

logger = logging.getLogger("setter.groq")
BASE_URL = os.environ.get("GROQ_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
MODEL = os.environ.get("GROQ_MODEL", "qwen/qwen3.8-27b")
COMPLETION_TOKENS = max(80, int(os.environ.get("MAX_COMPLETION_TOKENS", "450")))
CONCURRENCY = max(1, int(os.environ.get("GROQ_CONCURRENCY", "1")))
SEMAPHORE = threading.Semaphore(CONCURRENCY)
PRIMARY_KEY = os.environ.get("GROQ_API_KEY", "").strip()
API_KEYS = list(dict.fromkeys(
    key.strip()
    for key in [*os.environ.get("GROQ_API_KEYS", "").replace("\n", ",").split(","), PRIMARY_KEY]
    if key.strip()
))
ROTATE_ON_429 = os.environ.get("GROQ_ROTATE_ON_429", "0").strip().lower() in {"1", "true", "yes", "on"}
CACHING_MODELS = {"openai/gpt-oss-20b", "openai/gpt-oss-120b", "openai/gpt-oss-safeguard-20b"}
_KEY_CACHE: dict[str, dict[str, Any]] = {}
_KEY_LOCK = threading.Lock()
_KEY_CURSOR = 0


def estimate_tokens(text: str) -> int:
    """Cheap conservative estimate, used for prompt sizing/logging only."""
    return max(1, (len(str(text)) + 3) // 4 + 4)


def parse_model_json(content: Any) -> dict[str, Any] | None:
    if not isinstance(content, str):
        return None
    candidates = [content.strip()]
    start, end = content.find("{"), content.rfind("}")
    if start >= 0 and end > start:
        candidates.append(content[start:end + 1])
    for candidate in candidates:
        candidate = candidate.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def _cache_key(key: str, *, retry_after: float = 0, reason: str = "") -> None:
    with _KEY_LOCK:
        _KEY_CACHE[key] = {"checked_at": time.time(), "retry_after": retry_after, "reason": reason}


def _ordered_keys() -> list[str]:
    global _KEY_CURSOR
    now = time.time()
    with _KEY_LOCK:
        usable = [key for key in API_KEYS if _KEY_CACHE.get(key, {}).get("retry_after", 0) <= now]
        if not usable:
            return []
        start = _KEY_CURSOR % len(usable)
        _KEY_CURSOR += 1
        return usable[start:] + usable[:start]


def _retry_delay(response: requests.Response) -> int:
    values = [response.headers.get("retry-after", "")]
    values.extend((response.headers.get("x-ratelimit-reset-requests", ""),
                   response.headers.get("x-ratelimit-reset-tokens", "")))
    match = re.search(r"try again in\s*([\d.]+)\s*s", response.text or "", re.I)
    if match:
        values.append(match.group(1))
    for value in values:
        value = str(value).strip().lower()
        if not value:
            continue
        try:
            seconds = float(value)
        except ValueError:
            units = re.findall(r"(\d+(?:\.\d+)?)(h|m|s)", value)
            seconds = sum(float(amount) * {"h": 3600, "m": 60, "s": 1}[unit]
                          for amount, unit in units)
        if seconds > 0:
            return min(int(seconds + 0.999), 86400)
    return 15


def _error_detail(response: requests.Response) -> str:
    try:
        detail = response.json().get("error", {}).get("message", "")
    except (ValueError, AttributeError):
        detail = ""
    detail = str(detail or "Groq did not provide details")
    for key in API_KEYS:
        detail = detail.replace(key, "[redacted]")
    return detail[:350]


def _post(payload: dict[str, Any], key: str) -> requests.Response:
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    with SEMAPHORE:
        return requests.post(f"{BASE_URL}/chat/completions", headers=headers,
                             json=payload, timeout=90)


def _record_usage_event(event: dict[str, Any]) -> None:
    """Best-effort local token ledger; telemetry failures must not block replies."""
    try:
        from integrations.webhook_store import WebhookInbox
        WebhookInbox().record_model_usage(event)
    except Exception as exc:
        logger.warning("Local token usage could not be stored (%s)", type(exc).__name__)


def _one_pass(payload: dict[str, Any], *, trace_id: str | None = None):
    errors: list[str] = []
    delays: list[int] = []
    keys = _ordered_keys()
    if not keys:
        with _KEY_LOCK:
            cached = list(_KEY_CACHE.values())
            cooldowns = [v.get("retry_after", 0) for v in cached if v.get("retry_after", 0) > time.time()]
            auth_blocked = bool(cached) and all(v.get("reason") == "auth" for v in cached)
        if auth_blocked:
            return None, ["configured Groq key rejected (401/403); update the key"], []
        delay = max(1, int(min(cooldowns) - time.time() + 0.999)) if cooldowns else 15
        return None, ["provider cooldown"], [delay]

    for index, key in enumerate(keys, 1):
        try:
            response = _post(payload, key)
        except requests.RequestException as exc:
            _cache_key(key, retry_after=time.time() + 10, reason="network")
            errors.append(type(exc).__name__)
            log_event(logger, logging.WARNING, "groq_transport_error", event_id=trace_id,
                      key_slot=index, error_type=type(exc).__name__)
            continue

        if response.ok:
            _cache_key(key)
            response._key_attempts = index
            return response, errors, delays
        if response.status_code == 429:
            delay = _retry_delay(response)
            detail = _error_detail(response)
            delays.append(delay)
            errors.append(f"429: {detail}")
            if ROTATE_ON_429 and len(API_KEYS) > 1:
                _cache_key(key, retry_after=time.time() + delay, reason="rate_limit")
                log_event(logger, logging.WARNING, "groq_rate_limited_key", event_id=trace_id,
                          key_slot=index, cooldown_seconds=delay)
                continue
            _cache_key(key, retry_after=time.time() + delay, reason="rate_limit")
            log_event(logger, logging.WARNING, "groq_rate_limited", event_id=trace_id,
                      cooldown_seconds=delay, provider_detail=detail)
            return None, errors, delays

        status = response.status_code
        if status in (401, 403):
            _cache_key(key, retry_after=time.time() + 3600, reason="auth")
        elif status >= 500:
            _cache_key(key, retry_after=time.time() + 15, reason="server")
        else:
            _cache_key(key)
        errors.append(f"HTTP {status}")
        log_event(logger, logging.WARNING, "groq_request_rejected", event_id=trace_id,
                  key_slot=index, http_status=status)
    return None, errors, delays


def groq_json_call(messages, model, max_tokens, *, temperature=0.0, trace_id=None):
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_completion_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    if model.startswith("openai/gpt-oss"):
        payload["reasoning_effort"] = "low"
    estimated = sum(estimate_tokens(message["content"]) + 4 for message in messages)
    started = time.monotonic()
    trace_hash = event_fingerprint(trace_id) if trace_id else None
    log_event(logger, logging.INFO, "groq_request_started", event_id=trace_id,
              model=model, estimated_input_tokens=estimated)
    if not API_KEYS:
        _record_usage_event({
            "trace_id": trace_hash, "model": model, "status": "not_configured",
            "estimated_input_tokens": estimated, "estimated_attempted_input_tokens": 0,
            "key_attempts": 0, "latency_ms": int((time.monotonic() - started) * 1000),
        })
        raise RuntimeError("Add GROQ_API_KEY or GROQ_API_KEYS to .env, then restart the app.")
    try:
        response, errors, delays = _one_pass(payload, trace_id=trace_id)
    except Exception as exc:
        _record_usage_event({
            "trace_id": trace_hash, "model": model, "status": "transport_error",
            "estimated_input_tokens": estimated, "estimated_attempted_input_tokens": estimated,
            "key_attempts": 1, "latency_ms": int((time.monotonic() - started) * 1000),
            "error_type": type(exc).__name__,
        })
        raise
    if response is None:
        attempts = len(errors) if errors and errors != ["provider cooldown"] else 0
        _record_usage_event({
            "trace_id": trace_hash, "model": model,
            "status": "rate_limited" if delays else "provider_error",
            "estimated_input_tokens": estimated,
            "estimated_attempted_input_tokens": estimated * attempts,
            "key_attempts": attempts,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "error_type": "ProviderRequestError",
        })
        if delays:
            # Retry as soon as the first configured account becomes eligible.
            delay = min(delays)
            detail = next((error.partition(": ")[2] for error in errors if error.startswith("429: ")), "")
            suffix = f" Provider detail: {detail}" if detail else ""
            raise RuntimeError(f"Groq rate limit (429). Retry in about {delay}s.{suffix}")
        raise RuntimeError("All Groq keys failed for this request (" + ", ".join(errors) + ").")

    try:
        data = response.json()
        raw_usage = data.get("usage") or {}
        body = data["choices"][0]["message"]["content"]
        result = parse_model_json(body)
    except (ValueError, KeyError, IndexError, TypeError):
        raw_usage, result = {}, None
    cached = (raw_usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
    usage = {
        "prompt_tokens": raw_usage.get("prompt_tokens") or estimated,
        "completion_tokens": raw_usage.get("completion_tokens") or 0,
        "cached_tokens": cached,
        "total_tokens": raw_usage.get("total_tokens") or estimated,
        "estimated_request_tokens": estimated,
        "key_attempts": getattr(response, "_key_attempts", 1),
        "model": model,
    }
    if result is None:
        _record_usage_event({
            "trace_id": trace_hash, "model": model, "status": "invalid_json",
            "prompt_tokens": usage["prompt_tokens"], "completion_tokens": usage["completion_tokens"],
            "cached_tokens": cached, "estimated_input_tokens": estimated,
            "estimated_attempted_input_tokens": estimated * usage["key_attempts"],
            "key_attempts": usage["key_attempts"],
            "latency_ms": int((time.monotonic() - started) * 1000), "error_type": "InvalidModelJSON",
        })
        raise RuntimeError("Groq returned unreadable JSON for the setter turn. Try sending again.") from None
    _record_usage_event({
        "trace_id": trace_hash, "model": model, "status": "success",
        "prompt_tokens": usage["prompt_tokens"], "completion_tokens": usage["completion_tokens"],
        "cached_tokens": cached, "estimated_input_tokens": estimated,
        "estimated_attempted_input_tokens": estimated * usage["key_attempts"],
        "key_attempts": usage["key_attempts"],
        "latency_ms": int((time.monotonic() - started) * 1000),
    })
    log_event(logger, logging.INFO, "groq_request_completed", event_id=trace_id,
              prompt_tokens=usage["prompt_tokens"], completion_tokens=usage["completion_tokens"],
              cached_tokens=cached, key_attempts=usage["key_attempts"], model=model)
    return result, usage
