"""Reading a local Polarion repository with svnlook (no repository login). Needs Subversion's command line tools."""
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from pavs.app import build_context
from pavs.domain.enums import ProviderKind, ProviderState
from pavs.domain.config import Scope
from pavs.domain.errors import NotFound, PavsError
from pavs.domain.tasks import Actor, Permission, PermissionRefused, act_as, require
from pavs.engines.inspection.repo import AT_ONCE, RepoConfig
from pavs.infra.vault import MemoryBackend
from pavs.polarion import connection
from pavs.polarion.svn.local import LocalSvnReader, find_svnlook, is_repository

TOOLS = (Path("E:/polarion/bundled/svn/bin"), Path("E:/bundled/svn/bin"))


def _tool(name):
    for c in (os.environ.get("PAVS_SVN_TOOLS"), *map(str, TOOLS)):
        if c and (Path(c) / f"{name}.exe").is_file():
            return str(Path(c) / f"{name}.exe")
    return shutil.which(name)


needs_svn = pytest.mark.skipif(not (_tool("svnlook") and _tool("svnadmin") and _tool("svn")), reason="Subversion tools not installed")


@pytest.fixture
def repo(tmp_path):
    repo_dir = tmp_path / "repo"
    subprocess.run([_tool("svnadmin"), "create", str(repo_dir)], check=True, capture_output=True)
    work = tmp_path / "import"
    (work / ".polarion").mkdir(parents=True)
    (work / ".polarion" / "projects.xml").write_text('<projects><project id="acme_demo" path="/Acme/acme_demo"/></projects>')
    (work / "Acme" / "acme_demo" / ".polarion" / "pages").mkdir(parents=True)
    (work / "Acme" / "acme_demo" / ".polarion" / "pages" / "Demo Page.vm").write_text("#if($a)x#end")
    subprocess.run([_tool("svn"), "import", str(work), repo_dir.as_uri(), "-m", "test data"], check=True, capture_output=True)
    return str(repo_dir)


@needs_svn
def test_reader_lists_reads_and_reports_missing(repo):
    r = LocalSvnReader(repo, _tool("svnlook"), "http://localhost")
    assert is_repository(repo) and r.probe() == "1"
    assert sorted(r.list_dir("/")) == [".polarion/", "Acme/"]
    assert r.list_dir("Acme/acme_demo/.polarion/pages") == ["Demo Page.vm"]               # a name with a space survives
    assert "acme_demo" in r.read_text(".polarion/projects.xml")
    assert r.exists(".polarion/projects.xml") and not r.exists("nope/x.xml")
    with pytest.raises(NotFound):
        r.read_text("nope/x.xml")
    with pytest.raises(NotFound):
        r.list_dir("nope")
    assert r.url("Acme/acme_demo/.polarion/pages/Demo Page.vm") == "http://localhost/repo/Acme/acme_demo/.polarion/pages/Demo%20Page.vm"


@needs_svn
def test_reader_only_ever_runs_read_commands(repo, monkeypatch):
    seen = []
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: (seen.append(cmd[1]), real(cmd, *a, **k))[1])
    r = LocalSvnReader(repo, _tool("svnlook"), "http://localhost")
    r.probe(); r.list_dir("/"); r.read_text(".polarion/projects.xml"); r.exists("x")
    assert set(seen) <= {"youngest", "tree", "cat"}


@needs_svn
def test_svnlook_is_found_next_to_a_polarion_install(tmp_path):
    root = tmp_path / "polarion_root"
    (root / "bundled" / "svn" / "bin").mkdir(parents=True)
    exe = root / "bundled" / "svn" / "bin" / "svnlook.exe"
    exe.write_text("x")
    (root / "data" / "svn" / "repo").mkdir(parents=True)
    assert find_svnlook(root / "data" / "svn" / "repo") == str(exe)


@pytest.fixture
def mock_ctx(tmp_path, mock_server, monkeypatch):
    _, wsgi = mock_server("2606")
    c = build_context(db_path=tmp_path / "lr.sqlite3", vault_backend=MemoryBackend(), http_transport=wsgi, log_to_file=False)
    monkeypatch.setenv("PAVS_SVNLOOK", _tool("svnlook") or "")
    yield c
    c.close()


@needs_svn
def test_configured_local_repository_is_used_without_any_repository_login(mock_ctx, repo):
    out = mock_ctx.connections.quick_connect("https://mock.test/polarion", "admin", "admin-test-pw", local_repo=repo)
    svn = out.profile.provider(ProviderKind.SVN)
    assert svn.state == ProviderState.AUTHENTICATED and "svnlook" in svn.detail and "no repository login" in svn.detail
    assert mock_ctx.environments.get(out.environment.id).local_repo_path == repo
    session = mock_ctx.connections.session(out.environment.id)
    assert RepoConfig(session.svn).project_root("acme_demo") == "Acme/acme_demo/.polarion"


@needs_svn
def test_localhost_falls_back_to_the_local_repository_when_the_login_is_refused(mock_ctx, repo, monkeypatch):
    monkeypatch.setattr(connection, "find_local_repository", lambda: repo)
    out = mock_ctx.connections.quick_connect("http://localhost/polarion", "admin", "admin-test-pw",
                                             svn_user="admin", svn_password="wrong-repository-password")
    svn = out.profile.provider(ProviderKind.SVN)
    assert svn.state == ProviderState.AUTHENTICATED and "refused the login" in svn.detail
    # a server that is not on this computer never falls back to local files
    out = mock_ctx.connections.quick_connect("https://polarion.example.org/polarion", "admin", "admin-test-pw",
                                             svn_user="admin", svn_password="wrong-repository-password")
    assert out.profile.provider(ProviderKind.SVN).state == ProviderState.AUTH_FAILED


def test_a_bad_local_folder_is_explained_and_the_http_result_is_kept(mock_ctx, tmp_path):
    out = mock_ctx.connections.quick_connect("https://mock.test/polarion", "admin", "admin-test-pw", local_repo=str(tmp_path))
    assert any("not a Subversion repository folder" in w for w in out.profile.warnings)
    svns = [p for p in out.profile.providers if p.kind == ProviderKind.SVN]
    assert len(svns) == 1 and svns[0].state == ProviderState.AUTHENTICATED          # the normal /repo login still worked
    out = mock_ctx.connections.quick_connect("https://mock.test/polarion", "admin", "admin-test-pw", svn_user="admin",
                                             svn_password="wrong", local_repo=str(tmp_path))
    svns = [p for p in out.profile.providers if p.kind == ProviderKind.SVN]
    assert len(svns) == 1 and svns[0].state == ProviderState.AUTH_FAILED


@needs_svn
def test_a_server_on_a_non_default_port_never_borrows_the_local_repository(mock_ctx, repo, monkeypatch):
    """A mock, tunnel or test copy on 127.0.0.1:8810 must not silently show the real local repository's files."""
    monkeypatch.setattr(connection, "find_local_repository", lambda: repo)
    out = mock_ctx.connections.quick_connect("http://127.0.0.1:8810/polarion", "admin", "admin-test-pw",
                                             svn_user="admin", svn_password="wrong-repository-password")
    assert out.profile.provider(ProviderKind.SVN).state == ProviderState.AUTH_FAILED
    out = mock_ctx.connections.quick_connect("http://127.0.0.1:8810/polarion", "admin", "admin-test-pw",
                                             svn_user="admin", svn_password="wrong-repository-password", local_repo=repo)
    assert out.profile.provider(ProviderKind.SVN).state == ProviderState.AUTHENTICATED       # explicit choice is honoured


# ---------------------------------------------------------------- speed: read once per revision, several files side by side
def _commit(repo, path, text):
    """A person changes one file in the repository."""
    work = Path(repo).parent / f"wc{len(list(Path(repo).parent.glob('wc*')))}"
    subprocess.run([_tool("svn"), "checkout", Path(repo).as_uri(), str(work)], check=True, capture_output=True)
    f = work / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    subprocess.run([_tool("svn"), "add", "--force", "--parents", str(f)], check=True, capture_output=True)
    subprocess.run([_tool("svn"), "commit", str(work), "-m", "change"], check=True, capture_output=True)


@needs_svn
def test_a_file_is_read_again_only_after_the_repository_changed(repo, monkeypatch):
    programs, real = [], subprocess.run
    reader = LocalSvnReader(repo, _tool("svnlook"), "http://localhost")
    page = "Acme/acme_demo/.polarion/pages/Demo Page.vm"

    def look():
        programs.clear()
        monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: (programs.append(cmd[1]), real(cmd, *a, **k))[1])
        c = RepoConfig(reader)
        seen = c.project_root("acme_demo"), c.list("Acme/acme_demo/.polarion/pages"), c.read(page), c.read("Acme/new.vm"), c.list("Acme/acme_demo/.polarion/none")
        monkeypatch.setattr(subprocess, "run", real)
        return seen, list(programs)

    first, ran = look()
    assert first == ("Acme/acme_demo/.polarion", ["Demo Page.vm"], "#if($a)x#end", None, []) and ran.count("cat") == 3
    assert look() == (first, ["youngest"])                                     # nothing changed: only the revision is asked for
    _commit(repo, page, "new text")
    _commit(repo, "Acme/new.vm", "now it exists")
    again, ran = look()
    assert again[2:4] == ("new text", "now it exists") and ran.count("cat") == 3


@needs_svn
def test_a_repository_that_was_replaced_is_read_again(repo):
    """A restored backup can have the same revision number and other contents."""
    reader = LocalSvnReader(repo, _tool("svnlook"), "http://localhost")
    before = reader.pinned()
    assert reader.pinned() is before
    current = Path(repo) / "db" / "current"
    os.utime(current, ns=(1, 1))
    assert reader.pinned() is not before and reader.pinned().revision == before.revision


@needs_svn
def test_one_reading_stays_at_one_revision(repo):
    """A commit in the middle of an inspection must not give a mixture of two states."""
    page = "Acme/acme_demo/.polarion/pages/Demo Page.vm"
    reader = LocalSvnReader(repo, _tool("svnlook"), "http://localhost")
    c = RepoConfig(reader)
    assert c.project_root("acme_demo")
    _commit(repo, page, "changed meanwhile")
    assert c.read(page) == "#if($a)x#end" and RepoConfig(reader).read(page) == "changed meanwhile"
    assert reader.read_text(page) == "changed meanwhile"                       # the plain reader always shows the newest state


@needs_svn
def test_listing_at_a_revision_is_the_same_as_listing_folder_by_folder(repo):
    _commit(repo, ".polarion/hats/a b/tracker/x.xml", "<x/>")
    _commit(repo, ".polarion/hats/\u00e4/tracker/y.xml", "<y/>")
    r = LocalSvnReader(repo, _tool("svnlook"), "http://localhost")
    for d in (".polarion", ".polarion/hats", ".polarion/hats/a b/tracker", ".polarion/hats/\u00e4", "Acme", "Acme/acme_demo/.polarion/pages", "/"):
        assert r.pinned().list_dir(d) == r.list_dir(d), d
    c = RepoConfig(r)
    assert c.list(".polarion/hats") == ["a b/", "\u00e4/"] and c.read(".polarion/hats/\u00e4/tracker/y.xml") == "<y/>"
    for gone in (".polarion/none", "none/.polarion/x"):
        with pytest.raises(NotFound):
            r.pinned().list_dir(gone)


class SlowFiles:
    """A reader that needs a moment for every file and can refuse."""

    def __init__(self, bad=(), error=None):
        self.bad, self.error, self.asked, self.now, self.most, self.lock = bad, error, [], 0, 0, threading.Lock()

    def list_dir(self, path):
        return [f"f{i:02}.xml" for i in range(20)] + ["sub/", "note.txt"]

    def read_text(self, path):
        with self.lock:
            self.asked.append(path)
            self.now += 1
            self.most = max(self.most, self.now)
        time.sleep(0.02)
        with self.lock:
            self.now -= 1
        require(Permission.READ_CONFIG)
        if path.rsplit("/", 1)[-1] in self.bad:
            raise self.error
        return f"text of {path}"


def test_files_are_read_side_by_side_but_come_in_order():
    r = SlowFiles()
    files = RepoConfig(r).files(Scope.GLOBAL, None, "tracker/fields", ".xml")
    assert [(n, t) for n, t, _ in files] == [(f"f{i:02}.xml", f"text of .polarion/tracker/fields/f{i:02}.xml") for i in range(20)]
    assert 1 < r.most <= AT_ONCE and len(r.asked) == len(set(r.asked)) == 20


def test_a_server_that_refuses_is_not_asked_for_every_file():
    r = SlowFiles(bad={"f01.xml"}, error=PavsError("the server is gone"))
    with pytest.raises(PavsError, match="the server is gone"):
        RepoConfig(r).files(Scope.GLOBAL, None, "tracker/fields", ".xml")
    assert len(r.asked) <= 2 + 2 * AT_ONCE
    r = SlowFiles(bad={"f01.xml"}, error=NotFound(404, "Not Found", "x"))      # a file that is gone is left out, the others are read
    assert len(RepoConfig(r).files(Scope.GLOBAL, None, "tracker/fields", ".xml")) == 19


def test_reading_side_by_side_does_not_lift_the_limits_of_an_agent():
    """The other threads act for the same agent: one without the permission stays without it."""
    with act_as(Actor("Reporting", frozenset())):
        with pytest.raises(PermissionRefused):
            RepoConfig(SlowFiles()).files(Scope.GLOBAL, None, "tracker/fields", ".xml")
    with act_as(Actor("Discovery", frozenset({Permission.READ_CONFIG}))):
        assert len(RepoConfig(SlowFiles()).files(Scope.GLOBAL, None, "tracker/fields", ".xml")) == 20
