"""OpenAI, NVIDIA NIM and every server that speaks the OpenAI chat-completions format."""
from __future__ import annotations

import json
import re

from ..domain.agents import ProviderType
from .base import LlmBadOutput, LlmBadRequest, LlmRefused, LlmRequest, LlmResponse, LlmTruncated
from .http import HttpClient

FORMATS = ("schema", "object", "prompt")            # strongest guarantee first
_FORMAT_ERROR = re.compile(r"response_format|json_schema|json_object|schema|guided|structured", re.I)


class OpenAiCompatibleClient(HttpClient):
    _format = 0                                     # remembered once a server has refused the stronger form

    def complete(self, req: LlmRequest) -> LlmResponse:
        while True:
            fmt = FORMATS[self._format] if req.schema else "prompt"
            try:
                return self._read(self._send("POST", "/chat/completions", self._body(req, fmt)), fmt, bool(req.schema))
            except LlmBadRequest as exc:
                if not req.schema or fmt == "prompt" or not _FORMAT_ERROR.search(str(exc)):
                    raise
                self._format += 1

    def _body(self, req: LlmRequest, fmt: str) -> dict:
        system = req.system
        if req.schema and fmt != "schema":
            system += "\n\nAnswer with one JSON object only, no other text. It must follow this JSON schema:\n" + json.dumps(req.schema)
        body: dict = {"model": self.cfg.model,
                      "messages": [{"role": "system", "content": system}] + [{"role": m.role, "content": m.text} for m in req.messages]}
        body["max_completion_tokens" if self.cfg.type == ProviderType.OPENAI else "max_tokens"] = req.max_output_tokens
        if req.schema and fmt == "schema":
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": req.schema_name, "schema": req.schema, "strict": True}}
        elif req.schema and fmt == "object":
            body["response_format"] = {"type": "json_object"}
        return body

    def _read(self, data: dict, fmt: str, structured: bool) -> LlmResponse:
        usage = data.get("usage") or {}
        tokens = dict(input_tokens=int(usage.get("prompt_tokens") or 0), output_tokens=int(usage.get("completion_tokens") or 0))
        try:
            choice = data["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError, TypeError):
            raise LlmBadOutput(f"{self.cfg.name} answered in an unknown format.") from None
        text, reason = msg.get("content") or "", choice.get("finish_reason")
        if msg.get("refusal") or reason == "content_filter":
            raise _with(LlmRefused(f"The model declined this request: {msg.get('refusal') or 'content filter'}"), tokens)
        if reason == "length":
            raise _with(LlmTruncated("The answer was longer than the allowed answer size."), tokens)
        notes = [f"This server does not support answer schemas; the format was requested in words ({fmt})."] if structured and fmt != "schema" else []
        return LlmResponse(text, str(data.get("model") or self.cfg.model), notes=notes, **tokens)

    def models(self) -> list[str]:
        data = self._send("GET", "/models")
        return sorted(str(m["id"]) for m in data.get("data") or [] if isinstance(m, dict) and m.get("id"))


def _with(exc, tokens: dict):
    exc.input_tokens, exc.output_tokens = tokens["input_tokens"], tokens["output_tokens"]
    return exc
