"""Claude, through the official SDK (optional extra: pip install "polarion-validation-studio[ai]")."""
from __future__ import annotations

from ..domain.agents import LlmProviderConfig
from .base import (LlmAuthError, LlmBadOutput, LlmBadRequest, LlmError, LlmRateLimited, LlmRefused, LlmRequest,
                   LlmResponse, LlmTooLong, LlmTruncated, LlmUnavailable)

INSTALL_HINT = 'The Claude SDK is not installed. Run: python -m pip install "anthropic>=2.25,<3"'
# Models whose safety check may decline a harmless request; Anthropic then re-runs it on another Claude model.
SERVER_FALLBACK = ("claude-fable-5-1", "claude-fable-5-2", "claude-opus-5", "claude-sonnet-5-5", "claude-sonnet-5-6")
FALLBACK_BETA = "server-side-fallback-2026-07-01"
NO_EFFORT = ("claude-haiku-4", "claude-sonnet-4-5", "claude-3")


class AnthropicClient:
    retries_itself = True

    def __init__(self, cfg: LlmProviderConfig, key: str | None, transport=None) -> None:
        try:
            import anthropic
        except ImportError:
            raise LlmBadRequest(INSTALL_HINT) from None
        self.cfg, self.sdk = cfg, anthropic
        kw: dict = dict(base_url=cfg.base_url, timeout=cfg.timeout_seconds, max_retries=2)
        if key:
            kw["api_key"] = key             # without a key the SDK uses ANTHROPIC_API_KEY or an `ant auth login` sign-in
        if transport is not None:
            kw["http_client"] = anthropic.DefaultHttpxClient(transport=transport)
        try:
            self.client = anthropic.Anthropic(**kw)
        except anthropic.AnthropicError as exc:
            raise LlmAuthError(f"{cfg.name}: {exc}") from None

    def close(self) -> None:
        self.client.close()

    def complete(self, req: LlmRequest) -> LlmResponse:
        model = self.cfg.model
        out: dict = {} if model.startswith(NO_EFFORT) else {"effort": "medium"}
        if req.schema:
            out["format"] = {"type": "json_schema", "schema": req.schema}
        kw: dict = dict(model=model, max_tokens=req.max_output_tokens, system=req.system,
                        messages=[{"role": m.role, "content": m.text} for m in req.messages])
        if out:
            kw["output_config"] = out
        if model.startswith(SERVER_FALLBACK):
            kw |= {"betas": [FALLBACK_BETA], "fallbacks": "default"}
        r = self._guard(lambda: self.client.beta.messages.create(**kw))
        tokens = (r.usage.input_tokens + (r.usage.cache_read_input_tokens or 0) + (r.usage.cache_creation_input_tokens or 0),
                  r.usage.output_tokens)
        problem: LlmError | None = None
        if r.stop_reason == "refusal":
            why = getattr(r.stop_details, "category", None) if r.stop_details else None
            problem = LlmRefused(f"Claude declined this request ({why or 'no category given'}).")
        elif r.stop_reason == "max_tokens":
            problem = LlmTruncated("The answer was longer than the allowed answer size.")
        elif r.stop_reason == "schema_enforcement_failed":
            problem = LlmBadOutput("Claude could not produce an answer in the required format.")
        elif r.stop_reason != "end_turn":
            problem = LlmBadOutput(f"Claude stopped unexpectedly ({r.stop_reason}).")
        if problem is not None:
            problem.input_tokens, problem.output_tokens = tokens
            raise problem
        texts = [b.text for b in r.content if b.type == "text"]
        text = (texts[-1] if req.schema else "".join(texts)) if texts else ""
        notes = [f"{model} declined; {r.model} answered instead."] if r.model and not r.model.startswith(model) else []
        return LlmResponse(text, r.model or model, *tokens, notes=notes)

    def models(self) -> list[str]:
        return [m.id for m in self._guard(lambda: list(self.client.models.list(limit=100)))]

    def _guard(self, call):
        a, name = self.sdk, self.cfg.name
        try:
            return call()
        except (a.AuthenticationError, a.PermissionDeniedError) as exc:
            raise LlmAuthError(f"{name} refused the sign-in (HTTP {exc.status_code}): {exc.message}") from None
        except a.NotFoundError as exc:
            raise LlmBadRequest(f"{name} does not know this model or address: {exc.message}") from None
        except a.RateLimitError as exc:
            raise LlmRateLimited(f"{name} is limiting requests: {exc.message}") from None
        except a.APIStatusError as exc:
            if exc.status_code >= 500:
                raise LlmUnavailable(f"{name} has a problem (HTTP {exc.status_code}): {exc.message}") from None
            if exc.status_code == 413 or "prompt is too long" in str(exc.message).lower():
                raise LlmTooLong(f"The input is too long for {name}: {exc.message}") from None
            raise LlmBadRequest(f"{name} rejected the request (HTTP {exc.status_code}): {exc.message}") from None
        except a.APIConnectionError as exc:
            raise LlmUnavailable(f"{name} cannot be reached: {type(exc).__name__}.") from None
        except (a.AnthropicError, TypeError) as exc:       # no credentials found: raised before anything is sent
            raise LlmAuthError(f"{name}: no usable API key or sign-in. {exc}") from None
