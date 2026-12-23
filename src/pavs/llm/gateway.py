"""Every model call goes through here: input size check, retry, fallback, usage, redacted log, answer validation."""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Callable, TypeVar

from pydantic import BaseModel, ValidationError

from ..domain.agents import LlmCall, LlmProviderConfig
from ..infra.redaction import SecretRegistry, redact_text, scrub
from .base import (LlmBadOutput, LlmCancelled, LlmClient, LlmError, LlmRequest, LlmResponse, LlmTooLong, Message,
                   request_tokens)

T = TypeVar("T", bound=BaseModel)
EXCERPT = 20_000
MAX_RETRIES = 2
MAX_WAIT = 30.0


class Gateway:
    """`chain`: the chosen provider first, then the fallback a person selected (if any)."""

    def __init__(self, chain: list[tuple[LlmProviderConfig, LlmClient]], record: Callable[[LlmCall], None],
                 run_id: str = "", cancel: threading.Event | None = None,
                 on_note: Callable[[str], None] | None = None) -> None:
        if not chain:
            raise LlmError("No AI provider is configured.")
        self.chain, self.record, self.run_id = chain, record, run_id
        self.cancel = cancel or threading.Event()
        self.note = on_note or (lambda m: None)

    def close(self) -> None:
        for _cfg, client in self.chain:
            client.close()

    @property
    def input_budget(self) -> int:
        """Tokens available for one request, for the smallest provider that may have to answer it."""
        return min(c.context_tokens - c.max_output_tokens for c, _ in self.chain)

    # ------------------------------------------------------------------ public calls
    def text(self, req: LlmRequest, agent: str) -> LlmResponse:
        return self._over_chain(lambda cfg, client: self._call(cfg, client, req, agent))

    def structured(self, req: LlmRequest, model: type[T], agent: str) -> tuple[T, LlmResponse]:
        """An answer that satisfies `model`, or an error. One correction round per provider."""
        def attempt(cfg, client):
            r = self._call(cfg, client, req, agent)
            try:
                return parse_answer(r.text, model), r
            except LlmBadOutput as exc:
                self.note(f"{cfg.name}: the answer did not have the required form; asking once more.")
                again = req.with_messages(Message("assistant", r.text or "(empty)"),
                                          Message("user", f"That answer cannot be used: {exc} Send the complete corrected JSON object only."))
                r = self._call(cfg, client, again, agent)
                return parse_answer(r.text, model), r
        return self._over_chain(attempt)

    # ------------------------------------------------------------------ internals
    def _over_chain(self, attempt):
        last: LlmError | None = None
        for i, (cfg, client) in enumerate(self.chain):
            if i:
                self.note(f"{self.chain[i - 1][0].name} could not answer ({last.code}); using the fallback {cfg.name}.")
            try:
                return attempt(cfg, client)
            except LlmError as exc:
                last = exc
                if not exc.fallback:
                    raise
        raise last

    def _call(self, cfg: LlmProviderConfig, client: LlmClient, req: LlmRequest, agent: str) -> LlmResponse:
        req = _outbound(req, cfg)
        need = request_tokens(req) + req.max_output_tokens
        if need > cfg.context_tokens:
            raise LlmTooLong(f"This input needs about {need:,} tokens, but {cfg.name} is set to {cfg.context_tokens:,}. "
                             "Nothing was cut off or sent.")
        tries = 1 if client.retries_itself else MAX_RETRIES + 1
        for n in range(tries):
            if self.cancel.is_set():
                raise LlmCancelled("Cancelled.")
            started = time.perf_counter()
            log = LlmCall(run_id=self.run_id, agent=agent, provider_id=cfg.id, provider=cfg.name, model=cfg.model,
                          request_excerpt=(scrub("\n\n".join(m.text for m in req.messages)) or "")[:EXCERPT])
            try:
                r = client.complete(req)
            except LlmError as exc:
                log.outcome, log.detail = exc.code, scrub(str(exc)) or ""
                log.input_tokens, log.output_tokens = exc.input_tokens, exc.output_tokens
                log.duration_ms = _ms(started)
                _price(log, cfg)
                self.record(log)
                if not exc.retry or n == tries - 1:
                    raise type(exc)(log.detail) from None
                wait = min(exc.retry_after if exc.retry_after is not None else 2.0 ** n, MAX_WAIT)
                self.note(f"{cfg.name}: {exc.code}; trying again in {wait:.0f} s.")
                if self.cancel.wait(wait):
                    raise LlmCancelled("Cancelled.") from None
                continue
            log.model, log.input_tokens, log.output_tokens = r.model or cfg.model, r.input_tokens, r.output_tokens
            log.response_excerpt = (scrub(r.text) or "")[:EXCERPT]
            log.duration_ms = _ms(started)
            _price(log, cfg)
            self.record(log)
            for note in r.notes:
                self.note(note)
            return r
        raise AssertionError("unreachable")  # pragma: no cover


def _price(log: LlmCall, cfg: LlmProviderConfig) -> None:
    """The cost at the prices of this moment. Without both prices there is none: half a sum would look like a whole one."""
    if cfg.price_in is not None and cfg.price_out is not None:
        log.cost, log.currency = (log.input_tokens * cfg.price_in + log.output_tokens * cfg.price_out) / 1_000_000, cfg.currency


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def _outbound(req: LlmRequest, cfg: LlmProviderConfig) -> LlmRequest:
    """Remove credentials from the text before it is sent. Very short known secrets are left out of the replacement:
    a test password such as 'admin' is also an ordinary word, and replacing it would change what a requirement says."""
    from dataclasses import replace
    known = tuple(s for s in SecretRegistry.values() if len(s) >= 8)
    msgs = tuple(Message(m.role, redact_text(m.text, known) or "") for m in req.messages)
    return replace(req, messages=msgs, max_output_tokens=min(req.max_output_tokens, cfg.max_output_tokens))


_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)
_THINK = re.compile(r"^\s*<think>.*?</think>\s*", re.S)


def parse_answer(text: str, model: type[T]) -> T:
    text = _THINK.sub("", text or "")               # some local models print their reasoning first
    m = _FENCE.match(text)
    try:
        data = json.loads(m.group(1) if m else text)
    except ValueError:
        raise LlmBadOutput("It is not valid JSON.") from None
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        errs = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:6]]
        raise LlmBadOutput("It does not follow the schema: " + "; ".join(errs) + ".") from None
