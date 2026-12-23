"""Google Gemini (generateContent)."""
from __future__ import annotations

from .base import LlmBadOutput, LlmRefused, LlmRequest, LlmResponse, LlmTruncated
from .http import HttpClient
from .openai_compat import _with

_BLOCKED = {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"}


class GeminiClient(HttpClient):
    def _headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self.key} if self.key else {}      # a header, never ?key= in the address

    def complete(self, req: LlmRequest) -> LlmResponse:
        gen: dict = {"maxOutputTokens": req.max_output_tokens}
        if req.schema:
            gen |= {"responseMimeType": "application/json", "responseJsonSchema": req.schema}
        body = {"systemInstruction": {"parts": [{"text": req.system}]}, "generationConfig": gen,
                "contents": [{"role": "model" if m.role == "assistant" else "user", "parts": [{"text": m.text}]} for m in req.messages]}
        model = self.cfg.model.removeprefix("models/")
        data = self._send("POST", f"/models/{model}:generateContent", body)
        u = data.get("usageMetadata") or {}
        tokens = dict(input_tokens=int(u.get("promptTokenCount") or 0),
                      output_tokens=int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0))
        blocked = (data.get("promptFeedback") or {}).get("blockReason")
        if blocked:
            raise _with(LlmRefused(f"Gemini declined this request: {blocked}"), tokens)
        try:
            cand = data["candidates"][0]
        except (KeyError, IndexError, TypeError):
            raise LlmBadOutput(f"{self.cfg.name} answered in an unknown format.") from None
        reason = cand.get("finishReason")
        if reason in _BLOCKED:
            raise _with(LlmRefused(f"Gemini declined this request: {reason}"), tokens)
        if reason == "MAX_TOKENS":
            raise _with(LlmTruncated("The answer was longer than the allowed answer size."), tokens)
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        return LlmResponse(text, str(data.get("modelVersion") or model), **tokens)

    def models(self) -> list[str]:
        out = [str(m.get("name", "")).removeprefix("models/") for m in self._send("GET", "/models?pageSize=200").get("models") or []
               if "generateContent" in (m.get("supportedGenerationMethods") or [])]
        return sorted(x for x in out if x)
