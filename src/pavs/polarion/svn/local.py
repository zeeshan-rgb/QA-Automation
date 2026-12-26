"""Read-only reader for a Polarion repository that lives on THIS computer (a local Polarion install).

It runs `svnlook` (bundled with Polarion) against the repository folder, so no repository login is needed. It can only
read: svnlook has no commands that change a repository. Same interface as SvnConfigReader, so the inspection,
script analysis and merge checks use it unchanged.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
from pathlib import Path
from urllib.parse import quote

from ...domain.errors import NotFound, PavsError

MAX_FILE_BYTES = 5 * 1024 * 1024
TIMEOUT_SECONDS = 30
CANDIDATE_REPOS = ("data/svn/repo", "polarion/data/svn/repo", "Polarion/data/svn/repo")


def find_svnlook(repo_path: str | Path) -> str | None:
    """PAVS_SVNLOOK, then the one bundled with Polarion next to the repository (<root>/bundled/svn/bin), then PATH."""
    candidates: list[Path] = []
    if os.environ.get("PAVS_SVNLOOK"):
        candidates.append(Path(os.environ["PAVS_SVNLOOK"]))
    repo = Path(repo_path)
    for parent in list(repo.parents)[:5]:
        candidates.append(parent / "bundled" / "svn" / "bin" / "svnlook.exe")
        candidates.append(parent / "bundled" / "svn" / "bin" / "svnlook")
    for c in candidates:
        if c.is_file():
            return str(c)
    return shutil.which("svnlook")


def is_repository(path: str | Path) -> bool:
    p = Path(path)
    return p.is_dir() and (p / "format").is_file() and (p / "db").is_dir()


def is_local_host(base_url: str) -> bool:
    """A Polarion on this computer on its normal port. A server on any other port (a test copy, a tunnel, a mock) is not
    assumed to own the local repository folder: for that, set the Local repository folder explicitly."""
    from urllib.parse import urlparse
    u = urlparse(base_url)
    return (u.hostname or "").lower() in ("localhost", "127.0.0.1", "::1") and u.port in (None, 80, 443)


def find_local_repository() -> str | None:
    """A Polarion repository in the usual place on any local drive (<drive>:/data/svn/repo)."""
    roots = [Path(f"{d}:/") for d in "CDEFGH"] if os.name == "nt" else [Path("/opt/polarion"), Path("/")]
    for root in roots:
        for rel in CANDIDATE_REPOS:
            c = root / rel
            if is_repository(c):
                return str(c)
    return None


def _names(listing: bytes) -> str:
    """svnlook prints file names in the code page of Windows, not in UTF-8: a name with an umlaut would not be found again."""
    try:
        return listing.decode("utf-8")
    except UnicodeDecodeError:
        return listing.decode("mbcs" if os.name == "nt" else "utf-8", "replace")


class LocalSvnReader:
    def __init__(self, repo_path: str | Path, svnlook: str, http_root: str) -> None:
        self.repo = str(Path(repo_path))
        self.svnlook = svnlook
        self.root = http_root.rstrip("/") + "/repo"      # only used to build the web address TortoiseSVN needs
        self._lock = threading.Lock()
        self._at: AtRevision | None = None
        self._state: tuple[str, int] | None = None

    def url(self, path: str) -> str:
        return f"{self.root}/{quote(path.lstrip('/'))}"

    def _run(self, *args: str) -> bytes:
        try:
            r = subprocess.run([self.svnlook, *args], capture_output=True, timeout=TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PavsError(f"svnlook could not be run: {type(exc).__name__}") from None
        if r.returncode != 0:
            err = r.stderr.decode("utf-8", "replace")
            if "E160013" in err or "does not exist" in err or "not found" in err.lower():
                raise NotFound(404, "Not Found", f"repository path {args[2] if len(args) > 2 else ''}")
            raise PavsError("svnlook: " + err.strip()[:200])
        return r.stdout

    def pinned(self) -> "AtRevision":
        """The repository as it is now. What was read before is used again only while the revision is still the same one:
        a revision never changes afterwards. The date of the file that holds the number tells a repository that was replaced by
        another one (a restored backup) with the same number."""
        revision = self.probe()
        try:
            state = (revision, (Path(self.repo) / "db" / "current").stat().st_mtime_ns)
        except OSError:
            state = (revision, 0)
        with self._lock:
            if self._at is None or self._state != state:
                self._at, self._state = AtRevision(self, revision), state
            return self._at

    def probe(self) -> str:
        """Youngest revision number (raises when the repository cannot be read)."""
        return self._run("youngest", self.repo).decode().strip()

    def read_text(self, path: str) -> str:
        data = self._run("cat", self.repo, "/" + path.strip("/"))
        if len(data) > MAX_FILE_BYTES:
            raise PavsError(f"{path} is larger than {MAX_FILE_BYTES // 1024 // 1024} MB")
        return data.decode("utf-8", "replace")

    def exists(self, path: str) -> bool:
        try:
            self._run("cat", self.repo, "/" + path.strip("/"))
            return True
        except NotFound:
            return False
        except PavsError:
            return True                                   # a directory: it exists

    def list_dir(self, path: str) -> list[str]:
        """Entries directly below `path`; directories end with '/'."""
        out = self._run("tree", self.repo, "/" + path.strip("/"), "--non-recursive")
        out = _names(out)
        names = []
        for i, line in enumerate(out.splitlines()):
            if i == 0 or not line.startswith(" "):
                continue                                  # the first line is the folder itself
            names.append(line[1:])
        return names


class AtRevision(LocalSvnReader):
    """One revision of the repository. Every file and folder is read from it once (starting svnlook is what takes the time)."""

    def __init__(self, reader: LocalSvnReader, revision: str) -> None:
        super().__init__(reader.repo, reader.svnlook, reader.root.removesuffix("/repo"))
        self.revision = revision
        self._known: dict[tuple[str, ...], bytes | None] = {}      # None: does not exist in this revision
        self._trees: dict[str, dict[str, list[str]]] = {}          # configuration folder -> {folder below it: its entries}
        self._tree_lock = threading.Lock()

    def pinned(self) -> "AtRevision":
        return self

    def probe(self) -> str:
        return self.revision

    def list_dir(self, path: str) -> list[str]:
        """All folders of a `.polarion` configuration are listed by one call, the first time one of them is asked for."""
        path = path.strip("/")
        parts = path.split("/")
        if ".polarion" not in parts:
            return super().list_dir(path)
        root = "/".join(parts[:parts.index(".polarion") + 1])
        with self._tree_lock:
            if root not in self._trees:
                self._trees[root] = self._tree(root)
        if path not in self._trees[root]:
            raise NotFound(404, "Not Found", f"repository path /{path}")
        return list(self._trees[root][path])

    def _tree(self, root: str) -> dict[str, list[str]]:
        folders: dict[str, list[str]] = {}
        for line in _names(self._run("tree", self.repo, "/" + root, "--full-paths")).splitlines():
            full = line.strip("/")
            if line.endswith("/"):
                folders[full] = []
            if full != root:
                parent, _, name = full.rpartition("/")
                folders[parent].append(name + ("/" if line.endswith("/") else ""))
        return folders

    def _run(self, *args: str) -> bytes:
        if args not in self._known:
            try:
                self._known[args] = super()._run(*args, "-r", self.revision)
            except NotFound:
                self._known[args] = None
        data = self._known[args]
        if data is None:
            raise NotFound(404, "Not Found", f"repository path {args[2] if len(args) > 2 else ''}")
        return data
