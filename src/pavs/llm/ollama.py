"""Local models through Ollama's own API.

Ollama's OpenAI-compatible address cannot set the context size, and Ollama then drops the start of a long prompt
without saying so. The native address accepts `num_ctx`, so the text that was sent is the text that is read.
"""
from __future__ import annotations

from .base import LlmBadOutput, LlmRequest, LlmResponse, LlmTruncated
from .http import HttpClient
from .openai_compat import _with


class OllamaClient(HttpClient):
    def complete(self, req: LlmRequest) -> LlmResponse:
        body: dict = {"model": self.cfg.model, "stream": False,
                      "messages": [{"role": "system", "content": req.system}] + [{"role": m.role, "content": m.text} for m in req.messages],
                      "options": {"num_ctx": self.cfg.context_tokens, "num_predict": req.max_output_tokens}}
        if req.schema:
            body["format"] = req.schema
        data = self._send("POST", "/api/chat", body)
        tokens = dict(input_tokens=int(data.get("prompt_eval_count") or 0), output_tokens=int(data.get("eval_count") or 0))
        msg = data.get("message")
        if not isinstance(msg, dict):
            raise LlmBadOutput(f"{self.cfg.name} answered in an unknown format.")
        if data.get("done_reason") == "length":
            raise _with(LlmTruncated("The answer was longer than the allowed answer size."), tokens)
        return LlmResponse(msg.get("content") or "", str(data.get("model") or self.cfg.model), **tokens)

    def models(self) -> list[str]:
        return sorted(str(m["name"]) for m in self._send("GET", "/api/tags").get("models") or [] if m.get("name"))
