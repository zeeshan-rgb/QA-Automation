"""The supported provider types. Adding one means one entry here and, if its format is new, one client class."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ..domain.agents import LlmProviderConfig, ProviderType
from .anthropic_client import AnthropicClient
from .base import LlmClient
from .gemini import GeminiClient
from .ollama import OllamaClient
from .openai_compat import OpenAiCompatibleClient


@dataclass(frozen=True)
class ProviderKindInfo:
    type: ProviderType
    label: str
    base_url: str
    needs_key: bool
    factory: Callable[..., LlmClient]
    default_model: str = ""             # only where the current name is certain; otherwise "Load models" fills the list
    context_tokens: int = 32_000
    hint: str = ""


REGISTRY: dict[ProviderType, ProviderKindInfo] = {i.type: i for i in (
    ProviderKindInfo(ProviderType.ANTHROPIC, "Anthropic Claude", "https://api.anthropic.com", False, AnthropicClient,
                     "claude-opus-5-6", 200_000,
                     "Leave the key empty to use ANTHROPIC_API_KEY or an 'ant auth login' sign-in on this computer. "
                     "Claude Opus 5.6 needs 30-day data retention at Anthropic."),
    ProviderKindInfo(ProviderType.OPENAI, "OpenAI", "https://api.openai.com/v1", True, OpenAiCompatibleClient, context_tokens=128_000),
    ProviderKindInfo(ProviderType.GEMINI, "Google Gemini", "https://generativelanguage.googleapis.com/v1beta", True, GeminiClient,
                     context_tokens=200_000),
    ProviderKindInfo(ProviderType.NVIDIA, "NVIDIA NIM / Nemotron", "https://integrate.api.nvidia.com/v1", True, OpenAiCompatibleClient),
    ProviderKindInfo(ProviderType.OLLAMA, "Ollama (local models)", "http://localhost:11434", False, OllamaClient, context_tokens=16_000,
                     hint="Runs on this computer: no text leaves it. A larger context needs more memory."),
    ProviderKindInfo(ProviderType.COMPATIBLE, "Other OpenAI-compatible server", "https://", False, OpenAiCompatibleClient,
                     hint="The address up to and including /v1. Set the context size to what the server really allows."),
)}


def create_client(cfg: LlmProviderConfig, key: str | None, transport=None) -> LlmClient:
    return REGISTRY[cfg.type].factory(cfg, key, transport)
