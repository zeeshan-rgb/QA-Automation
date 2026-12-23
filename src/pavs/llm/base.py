"""The contract every provider client fulfils, and the errors they translate to."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from ..domain.errors import PavsError


@dataclass(frozen=True)
class Message:
    role: str                           # "user" | "assistant"
    text: str


@dataclass(frozen=True)
class LlmRequest:
    system: str
    messages: tuple[Message, ...]
    schema: dict[str, Any] | None = None        # JSON schema the answer must follow
    schema_name: str = "answer"
    max_output_tokens: int = 8_000

    def with_messages(self, *extra: Message) -> "LlmRequest":
        return replace(self, messages=self.messages + tuple(extra))


@dataclass
class LlmResponse:
    text: str
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    notes: list[str] = field(default_factory=list)


class LlmError(PavsError):
    """Base class. `retry`: the same request may work in a moment. `fallback`: another provider may answer it."""
    code = "error"
    retry = False
    fallback = True

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.input_tokens = 0           # a refused or cut-off answer is still paid for
        self.output_tokens = 0


class LlmAuthError(LlmError):
    code = "sign-in failed"


class LlmRateLimited(LlmError):
    code = "rate limited"
    retry = True


class LlmUnavailable(LlmError):
    code = "unavailable"
    retry = True


class LlmBadRequest(LlmError):
    code = "request rejected"


class LlmRefused(LlmError):
    code = "refused by the model"


class LlmTruncated(LlmError):
    code = "answer cut off"


class LlmBadOutput(LlmError):
    code = "unusable answer"


class LlmTooLong(LlmError):
    """The input does not fit. Never solved by cutting the input silently."""
    code = "input too long"


class LlmCancelled(LlmError):
    code = "cancelled"
    fallback = False


class LlmClient(Protocol):
    retries_itself: bool                # the official SDKs already retry; the gateway must not multiply that

    def complete(self, req: LlmRequest) -> LlmResponse: ...
    def models(self) -> list[str]: ...
    def close(self) -> None: ...


def estimate_tokens(text: str) -> int:
    """Deliberately pessimistic (3 characters per token), so a batch that is planned to fit does fit."""
    return len(text) // 3 + 1


def request_tokens(req: LlmRequest) -> int:
    import json
    schema = estimate_tokens(json.dumps(req.schema)) if req.schema else 0
    return estimate_tokens(req.system) + schema + sum(estimate_tokens(m.text) + 8 for m in req.messages)
