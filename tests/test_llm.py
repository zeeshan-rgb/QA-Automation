"""The provider-independent model layer. Every server here is a fake: no test talks to a real provider."""
import json

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from pavs.domain.agents import LlmProviderConfig, ProviderType
from pavs.infra.redaction import SecretRegistry
from pavs.llm.base import LlmAuthError, LlmBadOutput, LlmRefused, LlmRequest, LlmTooLong, LlmTruncated, LlmUnavailable, Message
from pavs.llm.gateway import Gateway, parse_answer
from pavs.llm.registry import REGISTRY, create_client


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str


REQ = LlmRequest("Be brief.", (Message("user", "Name it"),), schema=Answer.model_json_schema(), max_output_tokens=500)


def cfg(type_=ProviderType.COMPATIBLE, **kw):
    base = dict(name=type_.value, type=type_, base_url="https://ai.test/v1", model="m1", max_output_tokens=1000)
    return LlmProviderConfig(**(base | kw))


def openai(text='{"title":"x"}', **choice):
    return httpx.Response(200, json={"model": "m1", "choices": [{"message": {"content": text}, "finish_reason": "stop", **choice}],
                                     "usage": {"prompt_tokens": 7, "completion_tokens": 3}})


def gateway(*handlers, cfgs=None, monkeypatch=None):
    calls, notes = [], []
    cfgs = cfgs or [cfg(name=f"p{i}") for i in range(len(handlers))]
    chain = [(c, create_client(c, "key-123456", httpx.MockTransport(h))) for c, h in zip(cfgs, handlers)]
    g = Gateway(chain, calls.append, on_note=notes.append)
    if monkeypatch:
        monkeypatch.setattr(g.cancel, "wait", lambda s: False)
    return g, calls, notes


def test_addresses_that_would_expose_a_key_are_refused():
    for bad in ("http://ai.example.com/v1", "ftp://x", "https://user:pw@ai.test", "https://ai.test/v1?key=1", "https://"):
        with pytest.raises(ValidationError):
            cfg(base_url=bad)
    local = cfg(ProviderType.OLLAMA, base_url="http://localhost:11434/")
    assert local.is_local and local.usable and local.base_url.endswith("11434")
    assert not cfg().usable                        # a remote provider needs a recorded confirmation first


def test_every_provider_type_is_registered():
    assert set(REGISTRY) == set(ProviderType)


def test_openai_format_usage_and_weaker_format_when_schema_is_not_supported():
    seen = []

    def h(r):
        body = json.loads(r.content)
        seen.append(body)
        assert r.headers["authorization"] == "Bearer key-123456"
        if body.get("response_format", {}).get("type") == "json_schema":
            return httpx.Response(400, json={"error": {"message": "response_format json_schema is not supported"}})
        return openai()
    g, calls, notes = gateway(h)
    ans, r = g.structured(REQ, Answer, "analyst")
    assert ans.title == "x" and (r.input_tokens, r.output_tokens) == (7, 3)
    assert [b["response_format"]["type"] for b in seen] == ["json_schema", "json_object"]
    assert "JSON schema" in seen[1]["messages"][0]["content"] and notes
    assert calls[-1].outcome == "ok" and calls[-1].input_tokens == 7


def test_ollama_sets_the_context_size_and_gemini_keeps_the_key_out_of_the_address():
    def ollama(r):
        b = json.loads(r.content)
        assert r.url.path == "/api/chat" and b["options"]["num_ctx"] == 16_000 and b["format"]["type"] == "object"
        return httpx.Response(200, json={"message": {"content": '{"title":"o"}'}, "done_reason": "stop", "prompt_eval_count": 5, "eval_count": 2})

    def gemini(r):
        assert "key-123456" not in str(r.url) and r.headers["x-goog-api-key"] == "key-123456"
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "hidden", "thought": True}, {"text": '{"title":"g"}'}]},
                                                         "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 1, "thoughtsTokenCount": 2}})
    for c, h, want in ((cfg(ProviderType.OLLAMA, base_url="http://localhost:11434", context_tokens=16_000), ollama, "o"), (cfg(ProviderType.GEMINI), gemini, "g")):
        g, calls, _ = gateway(h, cfgs=[c])
        assert g.structured(REQ, Answer, "a")[0].title == want
    assert calls[0].output_tokens == 3


def test_claude_through_the_official_sdk():
    pytest.importorskip("anthropic")
    import httpx2
    seen = {}

    def reply(stop, text='{"title":"c"}', status=200):
        def h(r):
            seen["body"], seen["headers"] = json.loads(r.content), r.headers
            if status != 200:
                return httpx2.Response(status, json={"type": "error", "error": {"type": "authentication_error", "message": "bad key"}})
            return httpx2.Response(200, json={"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
                                              "content": [{"type": "text", "text": text}], "stop_reason": stop, "stop_sequence": None,
                                              "usage": {"input_tokens": 11, "output_tokens": 4}})
        c = cfg(ProviderType.ANTHROPIC, base_url="https://ai.test", model="claude-opus-5-6")
        return create_client(c, "key-123456", httpx2.MockTransport(h))
    r = reply("end_turn").complete(REQ)
    assert r.text == '{"title":"c"}' and (r.input_tokens, r.output_tokens) == (11, 4)
    assert seen["headers"]["authorization"] == "Bearer key-123456" and seen["body"]["fallbacks"] == "default"
    assert seen["body"]["output_config"]["format"]["type"] == "json_schema"
    for stop, err in (("refusal", LlmRefused), ("max_tokens", LlmTruncated), ("schema_enforcement_failed", LlmBadOutput)):
        with pytest.raises(err) as e:
            reply(stop).complete(REQ)
        assert e.value.input_tokens == 11              # still paid for, so still counted
    with pytest.raises(LlmAuthError):
        reply("end_turn", status=401).complete(REQ)


def test_retry_then_fallback_and_every_call_is_logged(monkeypatch):
    g, calls, notes = gateway(lambda r: httpx.Response(503, text="down"), lambda r: openai(), monkeypatch=monkeypatch)
    assert g.structured(REQ, Answer, "a")[1].text
    assert [c.outcome for c in calls] == ["unavailable"] * 3 + ["ok"] and any("fallback p1" in n for n in notes)
    g, calls, _ = gateway(lambda r: httpx.Response(503, text="down"), monkeypatch=monkeypatch)
    with pytest.raises(LlmUnavailable):
        g.text(REQ, "a")
    g, calls, _ = gateway(lambda r: httpx.Response(401, json={"error": {"message": "no"}}))
    with pytest.raises(LlmAuthError):
        g.text(REQ, "a")
    assert len(calls) == 1                             # a wrong key is not retried


def test_one_correction_round_then_an_error():
    answers = iter(["not json", '{"title":"ok"}', "{}", "{}"])
    g, calls, _ = gateway(lambda r: openai(next(answers)))
    assert g.structured(REQ, Answer, "a")[0].title == "ok"
    with pytest.raises(LlmBadOutput):
        g.structured(REQ, Answer, "a")
    assert len(calls) == 4


def test_too_long_input_is_refused_not_cut():
    sent = []
    g, _, _ = gateway(lambda r: sent.append(r) or openai(), cfgs=[cfg(context_tokens=2000)])
    with pytest.raises(LlmTooLong):
        g.text(LlmRequest("s", (Message("user", "word " * 5000),)), "a")
    assert not sent


def test_secrets_are_neither_sent_nor_logged_and_redirects_are_not_followed():
    SecretRegistry.register("S3cret-Password", "admin")
    sent = []
    g, calls, _ = gateway(lambda r: sent.append(r.content.decode()) or openai("S3cret-Password"))
    g.text(LlmRequest("s", (Message("user", "The admin uses S3cret-Password"),)), "a")
    assert "S3cret-Password" not in sent[0] and "The admin uses" in sent[0]
    assert "S3cret-Password" not in calls[0].request_excerpt + calls[0].response_excerpt
    hosts = []
    g, _, _ = gateway(lambda r: hosts.append(r.url.host) or httpx.Response(307, headers={"location": "https://evil.test/"}))
    with pytest.raises(Exception, match="redirect"):
        g.text(REQ, "a")
    assert hosts == ["ai.test"]


def test_parse_answer_accepts_fences_and_reasoning_but_not_extra_fields():
    assert parse_answer('<think>hm</think>\n```json\n{"title":"a"}\n```', Answer).title == "a"
    with pytest.raises(LlmBadOutput):
        parse_answer('{"title":"a","verdict":"pass"}', Answer)
