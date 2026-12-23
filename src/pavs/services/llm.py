"""AI provider settings: keys in the vault, an explicit confirmation before text may leave the computer, model access."""
from __future__ import annotations

import getpass
import threading
from typing import Callable

from pydantic import ValidationError

from ..domain.agents import LlmProviderConfig
from ..domain.errors import ConfigurationError
from ..domain.models import Credentials, utcnow
from ..domain.tasks import Permission, require
from ..engines.agents.catalog import AGENTS, OFF_BY_DEFAULT
from ..infra.storage import AgentRepository, AuditLog, ProviderRepository
from ..infra.vault import CredentialVault
from ..llm.base import LlmError, LlmRequest, Message
from ..llm.gateway import Gateway
from ..llm.registry import REGISTRY, create_client
from .roles import Action, RoleService


RUN_PROVIDER = "run"                    # this agent uses the provider that is chosen for the run


class LlmService:
    def __init__(self, repo: ProviderRepository, calls: AgentRepository, vault: CredentialVault, audit: AuditLog, transport=None) -> None:
        self.repo, self.calls, self.vault, self.audit = repo, calls, vault, audit
        self.transport = transport                      # tests only
        self.roles: RoleService | None = None

    def _need(self, action: Action) -> None:
        if self.roles is not None:
            self.roles.require(action)

    # ------------------------------------------------------------------ settings
    def list(self) -> list[LlmProviderConfig]:
        return self.repo.list()

    def get(self, provider_id: str) -> LlmProviderConfig:
        cfg = self.repo.get(provider_id)
        if cfg is None:
            raise ConfigurationError("This AI provider is no longer configured.")
        return cfg

    def default(self) -> LlmProviderConfig | None:
        usable = [p for p in self.list() if p.usable]
        return next((p for p in usable if p.is_default), usable[0] if usable else None)

    def has_key(self, provider_id: str) -> bool:
        return self._key(provider_id) is not None

    def save(self, cfg: LlmProviderConfig, key: str = "", consent: bool = False) -> LlmProviderConfig:
        """`consent`: the user has just confirmed that requirement text may be sent to this address."""
        self._need(Action.MANAGE_AI)
        try:
            cfg = LlmProviderConfig.model_validate(cfg.model_dump())
        except ValidationError as exc:
            raise ConfigurationError("; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())) from None
        others = [p for p in self.list() if p.id != cfg.id]
        if any(p.name.lower() == cfg.name.lower() for p in others):
            raise ConfigurationError(f"An AI provider called '{cfg.name}' already exists.")
        if cfg.fallback_id and cfg.fallback_id not in {p.id for p in others}:
            raise ConfigurationError("The fallback must be another configured provider.")
        old = self.repo.get(cfg.id)
        if old is not None and (old.base_url != cfg.base_url or old.type != cfg.type):
            # a new address is a new recipient: neither the old key nor the old confirmation may carry over
            self.vault.delete(self._vault_key(cfg.id))
            cfg.consent_by, cfg.consent_at = "", None
        elif old is not None:
            cfg.consent_by, cfg.consent_at = old.consent_by, old.consent_at
        else:
            cfg.consent_by, cfg.consent_at = "", None
        if consent and not cfg.is_local:
            cfg.consent_by, cfg.consent_at = _user(), utcnow()
        if key.strip():
            self.vault.save(self._vault_key(cfg.id), Credentials(token=key.strip()))
        if cfg.is_default:
            for p in others:
                if p.is_default:
                    self.repo.save(p.model_copy(update={"is_default": False}))
        self.repo.save(cfg)
        self.audit.record("ai.provider_save", "ok", target=cfg.name,
                          detail={"type": cfg.type.value, "url": cfg.base_url, "model": cfg.model, "may_receive_text": cfg.usable, "key_changed": bool(key.strip())})
        return cfg

    def delete(self, provider_id: str) -> None:
        self._need(Action.MANAGE_AI)
        cfg = self.get(provider_id)
        self.vault.delete(self._vault_key(provider_id))
        self.repo.delete(provider_id)
        for p in self.list():
            if p.fallback_id == provider_id:
                self.repo.save(p.model_copy(update={"fallback_id": None}))
        self.audit.record("ai.provider_delete", "ok", target=cfg.name)

    @staticmethod
    def _vault_key(provider_id: str) -> str:
        return f"ai:{provider_id}"

    def _key(self, provider_id: str) -> str | None:
        creds = self.vault.load(self._vault_key(provider_id))
        return creds.token if creds else None

    def _key_for(self, cfg: LlmProviderConfig, typed: str) -> str | None:
        """A stored key is only used for the address it was stored for."""
        if typed.strip():
            return typed.strip()
        old = self.repo.get(cfg.id)
        return self._key(cfg.id) if old is not None and old.base_url == cfg.base_url and old.type == cfg.type else None

    # ------------------------------------------------------------------ talking to a provider
    def models(self, cfg: LlmProviderConfig, key: str = "") -> list[str]:
        """The provider's own model list. Blocking. Sends the key, no requirement text."""
        self._need(Action.MANAGE_AI)
        client = create_client(cfg, self._key_for(cfg, key), self.transport)
        try:
            return client.models()
        finally:
            client.close()

    def test(self, cfg: LlmProviderConfig, key: str = "") -> str:
        """One tiny request with a fixed sentence (no requirement text). Blocking."""
        self._need(Action.MANAGE_AI)
        if not cfg.model:
            raise ConfigurationError("Choose a model first.")
        client = create_client(cfg, self._key_for(cfg, key), self.transport)
        gw = Gateway([(cfg, client)], self.calls.add_call)
        try:
            r = gw.text(LlmRequest("Answer with one word.", (Message("user", "Reply with the word READY."),), max_output_tokens=1024), "connection test")
        except LlmError as exc:
            self.audit.record("ai.provider_test", "failed", target=cfg.name, detail=exc.code)
            raise
        finally:
            gw.close()
        self.audit.record("ai.provider_test", "ok", target=cfg.name)
        return f"{cfg.name} answered with model {r.model} ({r.input_tokens} tokens in, {r.output_tokens} out)."

    # ------------------------------------------------------------------ a model per agent
    def assignments(self) -> dict[str, str]:
        """{agent: provider id, RUN_PROVIDER or ''} for every agent that can use a model. '' is: without AI."""
        chosen = self.calls.agent_models()
        return {a.name: chosen.get(a.name, "" if a.name in OFF_BY_DEFAULT else RUN_PROVIDER) for a in AGENTS if a.uses_ai}

    def assign(self, agent: str, choice: str) -> None:
        """For runs that are started from now on. A run keeps what was chosen when it started."""
        self._need(Action.MANAGE_AI)
        now = self.assignments()
        if agent not in now:
            raise ConfigurationError(f"The agent '{agent}' uses no model.")
        if choice not in ("", RUN_PROVIDER):
            self.chain(choice)
        self.calls.agent_models(now | {agent: choice})
        self.audit.record("ai.agent_model", "ok", target=agent, detail={"model": "none" if not choice else "as chosen for the run" if choice == RUN_PROVIDER else self.get(choice).name})

    def for_run(self, provider_id: str) -> dict[str, str]:
        """{agent: provider id or ''} for a new run. Without a provider for the run no agent uses AI."""
        out = {a: provider_id if c == RUN_PROVIDER else c for a, c in self.assignments().items()} if provider_id else {}
        for p in set(out.values()) - {""}:
            self.chain(p)
        return out

    def chain(self, provider_id: str) -> list[LlmProviderConfig]:
        """The chosen provider and its fallback, checked: both must be allowed to receive the text."""
        first = self.get(provider_id)
        out = [first] + ([self.get(first.fallback_id)] if first.fallback_id else [])
        for p in out:
            if not p.usable:
                why = "is switched off" if not p.enabled else "has no model selected" if not p.model else \
                    "has not been confirmed as a place where requirement text may be sent"
                raise ConfigurationError(f"The AI provider '{p.name}' {why}. Open 'AI providers...' to change that.")
        return out

    def gateway(self, provider_id: str, run_id: str = "", cancel: threading.Event | None = None,
                on_note: Callable[[str], None] | None = None) -> Gateway:
        require(Permission.ASK_MODEL)
        chain = [(p, create_client(p, self._key(p.id), self.transport)) for p in self.chain(provider_id)]
        return Gateway(chain, self.calls.add_call, run_id, cancel, on_note)

    @staticmethod
    def kinds():
        return list(REGISTRY.values())


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # pragma: no cover
        return "unknown"
