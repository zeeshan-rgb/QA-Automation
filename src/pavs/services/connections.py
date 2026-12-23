"""Connect to environments and keep their latest ServerProfile."""
from __future__ import annotations

import threading
from contextlib import contextmanager
from dataclasses import dataclass

from pydantic import ValidationError

from ..domain.enums import AuthMethod, EnvironmentKind, ProviderKind
from ..domain.errors import PavsError, ServerExcluded
from ..domain.models import Credentials, Environment, ServerProfile, TlsSettings
from ..infra.storage import ProfileRepository
from ..polarion.connection import ConnectionManager, Progress, Session
from .access import AccessPolicy
from .environments import EnvironmentService
from .roles import Action, RoleDenied


@dataclass
class ConnectOutcome:
    ok: bool
    message: str
    environment: Environment | None = None
    profile: ServerProfile | None = None


class ConnectionService:
    def __init__(self, environments: EnvironmentService, profiles: ProfileRepository,
                 manager: ConnectionManager) -> None:
        self.environments = environments
        self.profiles = profiles
        self.manager = manager
        self.access: AccessPolicy | None = None
        self._sessions: dict[str, Session] = {}
        self._retired: list[Session] = []
        self._lock = threading.RLock()
        self._local = threading.local()

    # ------------------------------------------------------------------ several tasks, one connection
    @contextmanager
    def use(self):
        """Work that must not lose its connection: until the end, this thread keeps the sign-in it started with.
        If somebody connects again meanwhile, the old connection is closed when its last user is done."""
        if self._held() is not None:                # inside another `use` of the same thread
            yield
            return
        held = self._local.held = {}
        try:
            yield
        finally:
            self._local.held = None
            for s in held.values():
                self._release(s)

    def _held(self) -> dict[str, Session] | None:
        return getattr(self._local, "held", None)

    def _release(self, s: Session) -> None:
        with self._lock:
            s.users -= 1
            last = s.retired and s.users <= 0
            if last and s in self._retired:
                self._retired.remove(s)
        if last:
            s.close()

    def _replace(self, env_id: str, new: Session) -> None:
        held = self._held()
        with self._lock:
            old = self._sessions.get(env_id)
            self._sessions[env_id] = new
            mine = held.pop(env_id, None) if held is not None else None
            if old is not None:
                old.retired = True
                if old.users > 0:
                    self._retired.append(old)
        if mine is not None:
            self._release(mine)                     # closes it, unless another task still needs it
        if old is not None and old is not mine and old.users <= 0:
            old.close()

    def _current(self, env_id: str) -> Session | None:
        held = self._held()
        if held is None:
            return self._sessions.get(env_id)
        with self._lock:
            if env_id not in held and env_id in self._sessions:
                held[env_id] = self._sessions[env_id]
                held[env_id].users += 1
        return held.get(env_id)

    # ------------------------------------------------------------------ connecting
    def connect(self, env: Environment, progress: Progress | None = None) -> ServerProfile:
        """Blocking: run it in a worker thread from the UI."""
        self.environments._need(Action.RUN_TESTS)
        if self.access is not None:
            self.access.check(env.base_url)          # before anything is sent, a sign-in included
        creds = self.environments.credentials(env.id)
        session = self.manager.connect(env, creds, progress=progress)
        self._replace(env.id, session)
        self.profiles.add(session.profile)
        return session.profile

    def quick_connect(self, url: str, username: str = "", password: str = "", token: str = "",
                      read_config_files: bool = True, remember: bool = False, verify_tls: bool = True,
                      name: str = "", progress: Progress | None = None,
                      kind: EnvironmentKind = EnvironmentKind.DEVELOPMENT,
                      svn_user: str = "", svn_password: str = "", local_repo: str = "") -> ConnectOutcome:
        """The simple flow: URL + credentials -> connected, projects listed. Blocking (use a worker thread)."""
        username, token = username.strip(), token.strip()
        if not token and not (username and password):
            return ConnectOutcome(False, "Enter a username and password, or a Personal Access Token.")
        method = (AuthMethod.TOKEN_AND_PASSWORD if token and password else
                  AuthMethod.TOKEN if token else AuthMethod.PASSWORD)
        providers = [ProviderKind.REST, ProviderKind.SOAP]
        if read_config_files and (password or svn_password or local_repo.strip() or _local_url(url)):
            providers.append(ProviderKind.SVN)
        try:
            existing = self.environments.find_by_url(url)
            host = Environment(name="x", base_url=url).base_url.split("//", 1)[1].split("/", 1)[0]
            fields = dict(base_url=url, auth_method=method, username=username or None, providers_enabled=providers,
                          tls=TlsSettings(verify=verify_tls, ca_bundle=existing.tls.ca_bundle if existing else None), kind=kind, local_repo_path=local_repo.strip() or None)
            env = existing.model_copy(update=fields) if existing else Environment(name=name or host, **fields)
            env = Environment.model_validate(env.model_dump())
            if self.access is not None:
                self.access.check(env.base_url)      # an excluded server is not even saved
        except ServerExcluded as exc:
            return ConnectOutcome(False, str(exc))
        except (ValidationError, ValueError) as exc:
            msg = "; ".join(f"{e['loc'][0]}: {e['msg']}" for e in exc.errors()) if isinstance(exc, ValidationError) else str(exc)
            return ConnectOutcome(False, f"Check the connection details: {msg}")
        try:
            self.environments.save(env, Credentials(token=token or None, password=password or None,
                                                    svn_user=svn_user.strip() or None, svn_password=svn_password or None),
                                   keep_existing_secret=False, persist=remember)
            profile = self.connect(env, progress)
        except RoleDenied:
            raise
        except PavsError as exc:
            return ConnectOutcome(False, str(exc), env)
        return ConnectOutcome(*self._judge(profile), environment=env, profile=profile)

    @staticmethod
    def _judge(profile: ServerProfile) -> tuple[bool, str]:
        if not profile.reachable:
            why = profile.errors[0] if profile.errors else "the server did not answer"
            return False, f"Cannot reach the server: {why}"
        authed = [p for p in profile.providers if p.state.value == "authenticated" and p.kind.value in ("rest", "soap")]
        if authed:
            who = profile.current_user.id if profile.current_user else "the given account"
            return True, f"Connected to Polarion {profile.version.release or '(unknown version)'} as {who}."
        bad = [p for p in profile.providers if p.state.value == "auth_failed"]
        if bad:
            return False, ("Sign-in failed: " + "; ".join(f"{p.kind.value.upper()}: {p.detail}" for p in bad)
                           + ". Check the username/password or token.")
        off = [f"{p.kind.value.upper()}: {p.detail}" for p in profile.providers]
        return False, "The server is reachable but no sign-in was possible. " + "; ".join(off)

    def session(self, env_id: str) -> Session | None:
        s = self._current(env_id)
        if s is not None and self.access is not None and self.access.excluded_by(s.environment.base_url):
            self.disconnect_excluded()              # excluded while it was open, maybe by another window
            return None
        return s

    def sync_environment(self, env_id: str) -> Session | None:
        """Point the live session and its Write Guard at the CURRENT saved environment (approved test projects,
        test accounts and environment type may have changed since the connection was opened)."""
        s = self._current(env_id)
        for x in {id(x): x for x in (s, self._sessions.get(env_id)) if x is not None}.values():
            env = self.environments.get(env_id)
            x.environment = env
            x.guard.environment = env
        return s

    def latest_profile(self, env_id: str) -> ServerProfile | None:
        s = self._current(env_id)
        return s.profile if s else self.profiles.latest(env_id)

    def disconnect_excluded(self) -> int:
        """Close live sessions to servers that have just been excluded."""
        with self._lock:
            gone = [i for i, s in self._sessions.items() if self.access is not None and self.access.excluded_by(s.environment.base_url)]
            closing = [self._sessions.pop(i) for i in gone]     # at once, also when a task is using it
        for s in closing:
            s.close()
        return len(gone)

    def disconnect_all(self) -> None:
        with self._lock:
            closing = [*self._sessions.values(), *self._retired]
            self._sessions.clear()
            self._retired.clear()
        for s in closing:
            s.close()


def _local_url(url: str) -> bool:
    from urllib.parse import urlparse
    u = urlparse(url)
    return (u.hostname or "").lower() in ("localhost", "127.0.0.1", "::1") and u.port in (None, 80, 443)
