"""Shared OpenAI-compatible JSON completion client."""

from __future__ import annotations

import email.utils
import json
import logging
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, TypeVar
from urllib.parse import urlsplit

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    BadRequestError,
    OpenAI,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

# HTTP statuses worth retrying: request timeout, conflict/lock, rate limit, and server-side errors.
RETRYABLE_STATUS = {408, 409, 425, 429}


def is_local_llm_url(base_url: str) -> bool:
    """Return True when base_url points to a local loopback endpoint (e.g. Ollama)."""
    try:
        host = (urlsplit((base_url or "").strip()).hostname or "").lower()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff with jitter for transient LLM failures."""

    max_retries: int = 3
    base_delay: float = 1.5
    max_delay: float = 30.0

    @classmethod
    def from_settings(cls, settings: Any) -> "RetryPolicy":
        return cls(
            max_retries=max(0, int(getattr(settings, "llm_max_retries", 3))),
            base_delay=max(0.0, float(getattr(settings, "llm_retry_base_seconds", 1.5))),
            max_delay=max(0.0, float(getattr(settings, "llm_retry_max_seconds", 30.0))),
        )

    def backoff(self, attempt: int, rng: Callable[[], float] = random.random) -> float:
        """Delay before retry number ``attempt`` (1-based): equal jitter in [d/2, d], d capped."""
        ceiling = min(self.max_delay, self.base_delay * (2 ** max(0, attempt - 1)))
        return ceiling / 2 + rng() * ceiling / 2


def is_retryable_error(exc: BaseException) -> bool:
    """Timeouts, connection failures, 408/409/425/429 and 5xx are transient; other 4xx are not."""
    if isinstance(exc, (APITimeoutError, APIConnectionError)):
        return True
    if isinstance(exc, APIStatusError):
        status = int(getattr(exc, "status_code", 0) or 0)
        return status in RETRYABLE_STATUS or status >= 500
    return False


def retry_after_seconds(exc: BaseException) -> float | None:
    """Parse Retry-After / retry-after-ms headers from an API error response, if any."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    try:
        ms = headers.get("retry-after-ms")
        if ms is not None:
            return max(0.0, float(ms) / 1000.0)
    except (TypeError, ValueError):
        pass
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(str(raw))
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    return max(0.0, parsed.timestamp() - time.time())


def call_with_retry(
    fn: Callable[[], T],
    policy: RetryPolicy,
    *,
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] = random.random,
    describe: str = "LLM 请求",
) -> T:
    """Run ``fn`` retrying transient failures according to ``policy``."""
    attempt = 0
    while True:
        try:
            return fn()
        except Exception as exc:
            if not is_retryable_error(exc) or attempt >= policy.max_retries:
                raise
            attempt += 1
            delay = policy.backoff(attempt, rng)
            hinted = retry_after_seconds(exc)
            if hinted is not None:
                # Respect the server's hint, but never wait unboundedly long.
                delay = min(max(delay, hinted), max(policy.max_delay, 1.0) * 2)
            status = getattr(exc, "status_code", None)
            logger.warning(
                "%s失败（%s%s），%.1fs 后第 %d/%d 次重试",
                describe,
                type(exc).__name__,
                f" HTTP {status}" if status else "",
                delay,
                attempt,
                policy.max_retries,
            )
            sleep(delay)


def parse_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from an LLM response, tolerating markdown code fences."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            raise ValueError(f"LLM 返回内容不是有效 JSON: {raw_text[:200]}")
        data = json.loads(match.group(0))

    if not isinstance(data, dict):
        raise ValueError("LLM 返回 JSON 顶层必须是对象")
    return data


class OpenAICompatClient:
    """Thin wrapper around OpenAI-compatible chat completions returning JSON objects.

    Transient failures (timeouts, connection errors, 429, 5xx) are retried with exponential backoff
    and jitter, honouring Retry-After. Auth/validation errors (401/403/400/404/422) fail fast.
    The SDK's own retries are disabled so the policy here is the single source of truth.
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        timeout: float = 90.0,
        client: OpenAI | None = None,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        cleaned_key = (api_key or "").strip()
        if client is None and not cleaned_key:
            if is_local_llm_url(base_url):
                cleaned_key = "ollama"
            else:
                raise ValueError("未配置 LLM_API_KEY，请先在 .env 中填入你的 OpenAI 兼容接口密钥。")
        self.model = model
        self.retry = retry or RetryPolicy()
        self._sleep = sleep
        self.client = client or OpenAI(api_key=cleaned_key, base_url=base_url, timeout=timeout, max_retries=0)

    @classmethod
    def from_settings(cls, settings: Any, *, timeout: float | None = None, client: OpenAI | None = None) -> "OpenAICompatClient":
        return cls(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            timeout=float(timeout if timeout is not None else getattr(settings, "llm_timeout_seconds", 90.0)),
            client=client,
            retry=RetryPolicy.from_settings(settings),
        )

    def _create(self, **kwargs: Any) -> Any:
        return call_with_retry(
            lambda: self.client.chat.completions.create(**kwargs),
            self.retry,
            sleep=self._sleep,
        )

    def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        """Call chat completions and parse the response as a JSON object."""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        try:
            resp = self._create(
                model=self.model,
                messages=messages,
                temperature=temperature,
                response_format={"type": "json_object"},
            )
        except BadRequestError as exc:
            if "response_format" not in str(exc).lower():
                raise
            logger.info("Endpoint rejected response_format=json_object, retrying without it.")
            resp = self._create(
                model=self.model,
                messages=messages,
                temperature=temperature,
            )

        content = resp.choices[0].message.content or ""
        return parse_json_object(content)
