"""Shared HTTPS handling for the providers that are called without an SDK."""
from __future__ import annotations

from typing import Any

import httpx

from ..domain.agents import LlmProviderConfig
from .base import LlmAuthError, LlmBadOutput, LlmBadRequest, LlmError, LlmRateLimited, LlmTooLong, LlmUnavailable


class HttpClient:
    retries_itself = False

    def __init__(self, cfg: LlmProviderConfig, key: str | None, transport: httpx.BaseTransport | None = None) -> None:
        self.cfg, self.key = cfg, key
        # redirects stay off: a redirect would send the key and the text to an address nobody approved
        self.http = httpx.Client(timeout=httpx.Timeout(cfg.timeout_seconds, connect=min(15, cfg.timeout_seconds)),
                                 transport=transport, follow_redirects=False, headers=self._headers())

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"} if self.key else {}

    def close(self) -> None:
        self.http.close()

    def _send(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            r = self.http.request(method, self.cfg.base_url + path, json=body)
        except httpx.TimeoutException:
            raise LlmUnavailable(f"{self.cfg.name} did not answer within {self.cfg.timeout_seconds:.0f} s.") from None
        except httpx.HTTPError as exc:
            raise LlmUnavailable(f"{self.cfg.name} cannot be reached: {type(exc).__name__}.") from None
        if r.status_code >= 300:
            raise error_for(self.cfg.name, r)
        try:
            data = r.json()
        except ValueError:
            raise LlmBadOutput(f"{self.cfg.name} did not answer with JSON. Check the address.") from None
        if not isinstance(data, dict):
            raise LlmBadOutput(f"{self.cfg.name} answered in an unknown format. Check the address.")
        return data


def error_for(name: str, r: httpx.Response) -> LlmError:
    text = _message(r)
    s = r.status_code
    if s < 400:
        return LlmBadRequest(f"{name} answered with a redirect ({s}), which is not followed. Check the address.")
    if s in (401, 403):
        return LlmAuthError(f"{name} refused the sign-in (HTTP {s}): {text}")
    if s == 429:
        return LlmRateLimited(f"{name} is limiting requests: {text}", _retry_after(r))
    if s in (408, 409) or s >= 500:
        return LlmUnavailable(f"{name} has a problem (HTTP {s}): {text}", _retry_after(r))
    if s == 413 or "context length" in text.lower() or "context_length" in text.lower():
        return LlmTooLong(f"The input is too long for {name}: {text}")
    if s == 404:
        return LlmBadRequest(f"{name} does not know this model or address (HTTP 404): {text}")
    return LlmBadRequest(f"{name} rejected the request (HTTP {s}): {text}")


def _message(r: httpx.Response) -> str:
    try:
        data = r.json()
        if isinstance(data, list) and data:
            data = data[0]
        err = data.get("error", data) if isinstance(data, dict) else data
        msg = err.get("message") or err.get("detail") if isinstance(err, dict) else err
        return str(msg or data)[:400]
    except ValueError:
        return (r.text or "no details")[:200]


def _retry_after(r: httpx.Response) -> float | None:
    try:
        return max(0.0, float(r.headers.get("retry-after", "")))
    except ValueError:
        return None
