import os
import subprocess

import pytest

from geenii.utils import git_util
from geenii.utils.git_util import get_git_info, strip_url_credentials


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch, tmp_path):
    """Keep the user's git config out of the tests."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[user]\nname = Tester\nemail = t@example.test\n[init]\ndefaultBranch = main\n[protocol \"file\"]\nallow = always\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init")
    (path / "a.txt").write_text("a")
    git(path, "add", ".")
    git(path, "commit", "-m", "Add ä\n\nBody")
    return path


def test_not_a_repository(tmp_path):
    assert get_git_info(str(tmp_path)) is None


def test_subdirectory_of_a_repository_is_not_one(repo):
    (repo / "sub").mkdir()
    assert get_git_info(str(repo / "sub")) is None


def test_clean_repository(repo):
    info = get_git_info(str(repo))
    assert info.error is None
    assert (info.branch, info.upstream, info.ahead, info.behind) == ("main", None, None, None)
    assert info.commit.hash == git(repo, "rev-parse", "HEAD")
    assert (info.commit.author, info.commit.subject) == ("Tester", "Add ä")
    assert info.commit.date == int(git(repo, "log", "-1", "--format=%ct"))
    assert info.status == git_util.GitStatus(clean=True, staged=0, unstaged=0, untracked=0, conflicts=0)
    assert info.remotes == {}


def test_repository_without_commits(tmp_path):
    git(tmp_path, "init", "-b", "dev", "new")
    info = get_git_info(str(tmp_path / "new"))
    assert (info.branch, info.commit, info.error) == ("dev", None, None)


def test_status_counts(repo):
    (repo / "b.txt").write_text("b")
    git(repo, "add", "b.txt")
    (repo / "b.txt").write_text("changed")  # staged and unstaged
    git(repo, "mv", "a.txt", "renamed.txt")  # a deletion and an addition
    (repo / "dir").mkdir()
    (repo / "dir" / "x").write_text("")
    (repo / "dir" / "y").write_text("")
    (repo / "? odd\nname").write_text("")
    info = get_git_info(str(repo))
    assert info.status == git_util.GitStatus(clean=False, staged=3, unstaged=1, untracked=2, conflicts=0)


def test_conflicts(repo):
    git(repo, "checkout", "-b", "other")
    (repo / "a.txt").write_text("other")
    git(repo, "commit", "-am", "other")
    git(repo, "checkout", "main")
    (repo / "a.txt").write_text("main")
    git(repo, "commit", "-am", "main")
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, "merge", "other")
    assert get_git_info(str(repo)).status.conflicts == 1


def test_detached_head(repo):
    git(repo, "checkout", "--detach")
    info = get_git_info(str(repo))
    assert info.branch is None
    assert info.commit is not None


def test_upstream_and_worktree(repo, tmp_path):
    git(tmp_path, "clone", str(repo), "clone")
    clone = tmp_path / "clone"
    git(clone, "commit", "--allow-empty", "-m", "1")
    git(clone, "commit", "--allow-empty", "-m", "2")
    info = get_git_info(str(clone))
    assert (info.upstream, info.ahead, info.behind) == ("origin/main", 2, 0)
    assert info.remotes == {"origin": str(repo)}

    git(clone, "worktree", "add", "-b", "wt", str(tmp_path / "wt"))
    assert get_git_info(str(tmp_path / "wt")).branch == "wt"


def test_remotes_have_no_credentials(repo):
    git(repo, "remote", "add", "origin", "https://user:s3cret@example.test/x.git")
    git(repo, "remote", "add", "a.b", "git@example.test:x.git")
    git(repo, "config", "--global", "url.https://s3cret@example.test/.insteadOf", "git@example.test:")
    assert get_git_info(str(repo)).remotes == {
        "origin": "https://example.test/x.git",
        "a.b": "git@example.test:x.git",
    }


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://token@h/x", "https://h/x"),
        ("https://u:p@ss@h/x", "https://h/x"),
        ("https://h/x@y", "https://h/x@y"),
        ("ssh://git@h:22/x", "ssh://git@h:22/x"),
        ("ssh://git:pw@h/x", "ssh://git@h/x"),
        ("git@h:x.git", "git@h:x.git"),
        ("/local/path", "/local/path"),
    ],
)
def test_strip_url_credentials(url, expected):
    assert strip_url_credentials(url) == expected


def test_config_does_not_run_commands(repo, tmp_path):
    marker = tmp_path / "marker"
    script = tmp_path / "run.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n")
    script.chmod(0o755)
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "post-index-change").write_text(script.read_text())
    (hooks / "post-index-change").chmod(0o755)
    git(repo, "config", "core.fsmonitor", str(script))
    git(repo, "config", "gpg.program", str(script))
    git(repo, "config", "log.showSignature", "true")
    marker.unlink(missing_ok=True)
    os.utime(repo / "a.txt", (1, 1))  # would refresh the index
    assert get_git_info(str(repo)).error is None
    assert not marker.exists()


def test_git_env_is_ignored(repo, tmp_path, monkeypatch):
    git(tmp_path, "init", "-b", "other", "other")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other" / ".git"))
    assert get_git_info(str(repo)).branch == "main"


def test_errors(repo, tmp_path, monkeypatch):
    broken = repo / "broken"
    (broken / ".git").mkdir(parents=True)
    info = get_git_info(str(broken))  # not the repository around it
    assert "not a git repository" in info.error
    assert info.status is None

    monkeypatch.setattr(git_util, "GIT_TIMEOUT", 0.0001)
    assert "longer than" in get_git_info(str(repo)).error

    monkeypatch.setenv("PATH", str(tmp_path))
    assert "Could not run git" in get_git_info(str(repo)).error
