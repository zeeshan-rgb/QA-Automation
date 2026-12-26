"""Configuration files in the Polarion SVN repository, with project path resolution.

Layout (verified on 2606): global config under `/.polarion/...`; each project under
`<project path>/.polarion/...`, where the path comes from `/.polarion/projects.xml`
(e.g. drivepilot -> /Demo Projects/drivepilot).
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from typing import Callable

from ...domain.config import Scope, Source
from ...domain.enums import ProviderKind
from ...domain.errors import NotFound, PavsError
from ...polarion.svn.client import SvnConfigReader
from .parsers import parse_projects

GLOBAL_ROOT = ".polarion"
AT_ONCE = 4           # files read side by side: more did not make it faster, and a shared server should not notice us


class RepoConfig:
    def __init__(self, svn: SvnConfigReader) -> None:
        self._svn = svn
        self._ready = False
        self._projects: dict[str, str] | None = None
        self._text: dict[str, str | None] = {}
        self._dirs: dict[str, list[str]] = {}

    @property
    def svn(self) -> SvnConfigReader:
        """The reader; a local repository is held at one revision from the first read on."""
        if not self._ready:
            pin = getattr(self._svn, "pinned", None)
            if pin is not None:
                self._svn = pin()
            self._ready = True
        return self._svn

    # ------------------------------------------------------------------ paths
    def project_root(self, project_id: str) -> str | None:
        if self._projects is None:
            text = self.read(f"{GLOBAL_ROOT}/projects.xml")
            self._projects = parse_projects(text) if text else {}
        path = self._projects.get(project_id)
        return f"{path.strip('/')}/{GLOBAL_ROOT}" if path else None

    def base(self, scope: Scope, project_id: str | None) -> str | None:
        if scope == Scope.GLOBAL:
            return GLOBAL_ROOT
        return self.project_root(project_id) if project_id else None

    # ------------------------------------------------------------------ access
    def read(self, path: str) -> str | None:
        """File text, or None when the file does not exist."""
        path = path.strip("/")
        if path not in self._text:
            try:
                self._text[path] = self.svn.read_text(path)
            except NotFound:
                self._text[path] = None
        return self._text[path]

    def list(self, path: str) -> list[str]:
        """Entry names directly below a directory ('' list when missing). Dirs end with '/'."""
        path = path.strip("/")
        if path not in self._dirs:
            try:
                self._dirs[path] = self.svn.list_dir(path)
            except NotFound:
                self._dirs[path] = []
            except PavsError:
                self._dirs[path] = self._list_via_html(path)
        return self._dirs[path]

    def read_all(self, paths: list[str]) -> None:
        """Read several files side by side. Raises what the first one that failed raised, as reading them one by one does."""
        self._side_by_side(self.read, [p for p in dict.fromkeys(p.strip("/") for p in paths) if p not in self._text])

    def list_all(self, paths: list[str]) -> None:
        self._side_by_side(self.list, [p for p in dict.fromkeys(p.strip("/") for p in paths) if p not in self._dirs])

    def _side_by_side(self, fn: Callable[[str], object], paths: list[str]) -> None:
        if len(paths) < 2:
            for p in paths:
                fn(p)
            return
        self.svn                                    # held at one revision before the threads start
        with ThreadPoolExecutor(min(AT_ONCE, len(paths)), thread_name_prefix="repo") as pool:
            # each in a copy of this context: what the agent at work may do holds in the other threads too
            jobs = [pool.submit(copy_context().run, fn, p) for p in paths]
            try:
                for j in jobs:
                    j.result()
            except BaseException:
                pool.shutdown(wait=False, cancel_futures=True)      # do not go on asking a server that refuses
                raise

    def ahead(self, scope: Scope, project_id: str | None, rel_dirs: list[str], suffixes: tuple[str, ...]) -> None:
        """Fetch the files of many small folders side by side, before they are read one by one. A problem is not reported here:
        the reading that follows meets it again and says where it happened."""
        base = self.base(scope, project_id)
        if base is None:
            return
        dirs = [f"{base}/{d}".strip("/") for d in rel_dirs]
        try:
            self.list_all(dirs)
            self.read_all([f"{d}/{n}" for d in dirs for n in self.list(d) if n.endswith(suffixes)])
        except PavsError:
            pass

    def _list_via_html(self, path: str) -> list[str]:
        """Fallback when PROPFIND is not allowed: parse Apache's SVN directory index."""
        try:
            html = self.svn.read_text(path + "/")
        except PavsError:
            return []
        return [n for n in re.findall(r'<a href="([^"?/][^"]*)"', html) if n not in ("../",)]

    def files(self, scope: Scope, project_id: str | None, rel_dir: str, suffix: str) -> list[tuple[str, str, Source]]:
        """[(file name, text, source)] for files in <scope base>/<rel_dir> ending with suffix."""
        base = self.base(scope, project_id)
        if base is None:
            return []
        d = f"{base}/{rel_dir}".rstrip("/")
        out = []
        names = [n for n in self.list(d) if not n.endswith("/") and n.endswith(suffix)]
        self.read_all([f"{d}/{n}" for n in names])
        for name in names:
            text = self.read(f"{d}/{name}")
            if text is not None:
                out.append((name, text, self.source(f"{d}/{name}", scope)))
        return out

    def file(self, scope: Scope, project_id: str | None, rel_path: str) -> tuple[str, Source] | None:
        base = self.base(scope, project_id)
        if base is None:
            return None
        path = f"{base}/{rel_path}"
        text = self.read(path)
        return (text, self.source(path, scope)) if text is not None else None

    @staticmethod
    def source(path: str, scope: Scope) -> Source:
        return Source(provider=ProviderKind.SVN, location="/" + path.strip("/"), scope=scope)
