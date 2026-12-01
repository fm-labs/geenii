"""Read-only information about git repositories, from the `git` command."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field

GIT_TIMEOUT = 5.0  # seconds, per command

# Config of the repository that would make git run commands while reading. Note that this can't be complete
# (e.g. `git status` runs clean filters), so git must only be run in trusted directories.
_SAFE_CONFIG = {
    "core.fsmonitor": "false",
    "core.hooksPath": os.devnull,
    "safe.bareRepository": "explicit",
}


class GitError(Exception):
    """Running git failed."""


@dataclass(frozen=True)
class GitCommit:
    hash: str
    author: str
    date: int  # unix timestamp
    subject: str


@dataclass(frozen=True)
class GitStatus:
    """Numbers of changed files. A file with both staged and unstaged changes counts for both."""

    clean: bool
    staged: int
    unstaged: int
    untracked: int  # an untracked directory counts as one
    conflicts: int


@dataclass(frozen=True)
class GitInfo:
    branch: str | None = None  # None if HEAD is detached
    commit: GitCommit | None = None  # None if there are no commits yet
    upstream: str | None = None
    ahead: int | None = None  # None without upstream
    behind: int | None = None
    status: GitStatus | None = None
    remotes: dict[str, str] = field(default_factory=dict)  # urls by name, without credentials
    error: str | None = None


def _run_git(directory: str, *args: str, ok_codes: tuple[int, ...] = (0,)) -> str:
    # GIT_DIR and the like would make git look at another repository
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        LC_ALL="C",
        GIT_CEILING_DIRECTORIES=os.path.dirname(directory),  # don't use a repository the directory is inside of
        GIT_OPTIONAL_LOCKS="0",  # don't write the index
        GIT_NO_LAZY_FETCH="1",  # no network access in partial clones
        GIT_TERMINAL_PROMPT="0",
    )
    config_args = [a for key, value in _SAFE_CONFIG.items() for a in ("-c", f"{key}={value}")]
    try:
        p = subprocess.run(
            ["git", *config_args, *args],
            cwd=directory,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise GitError(f"git {args[0]} took longer than {GIT_TIMEOUT:g} seconds")
    except OSError as e:
        raise GitError(f"Could not run git: {e.strerror or e}")
    if p.returncode not in ok_codes:
        raise GitError(p.stderr.decode("utf-8", "replace").strip() or f"git {args[0]} failed")
    return p.stdout.decode("utf-8", "replace")


def strip_url_credentials(url: str) -> str:
    """The url without password, and without user name unless it is an ssh url (where it's not a secret)."""

    def replace(m: re.Match) -> str:
        user = m["userinfo"].split(":", 1)[0]
        return f"{m['scheme']}{user}@" if m["scheme"].lower() in ("ssh://", "git+ssh://") else m["scheme"]

    return re.sub(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)(?P<userinfo>[^/]*)@", replace, url)


def _remotes(directory: str) -> dict[str, str]:
    # not `git remote -v`, which rewrites urls by the user's `insteadOf` config. Exits with 1 if there are none
    out = _run_git(directory, "config", "--local", "--null", "--get-regexp", r"^remote\..*\.url$", ok_codes=(0, 1))
    remotes: dict[str, str] = {}
    for item in out.split("\0"):
        key, _, url = item.partition("\n")
        name = key.removeprefix("remote.").removesuffix(".url")
        if name and url:
            remotes.setdefault(name, strip_url_credentials(url))
    return remotes


def _last_commit(directory: str, oid: str) -> GitCommit:
    out = _run_git(
        directory,
        "log",
        "-1",
        "--no-show-signature",  # would run the configured gpg program
        "--encoding=UTF-8",
        "--format=%H%x00%an%x00%ct%x00%s",
        oid,
        "--",
    )
    commit_hash, author, date, subject = out.rstrip("\n").split("\0", 3)
    return GitCommit(hash=commit_hash, author=author, date=int(date), subject=subject)


def get_git_info(directory: str) -> GitInfo | None:
    """Information about the git repository (or worktree) in a directory, or None if it isn't the root of one.
    If git fails, only the `error` is set.

    Runs git, which may run commands from the repository's config: only use it for trusted directories.
    """
    directory = os.path.realpath(directory)
    if not os.path.lexists(os.path.join(directory, ".git")):
        return None
    try:
        out = _run_git(
            directory,
            "status",
            "--porcelain=v2",
            "--branch",
            "--ahead-behind",
            "--untracked-files=normal",
            "--ignore-submodules=dirty",
            "--no-renames",
            "-z",
        )
        headers: dict[str, str] = {}
        staged = unstaged = untracked = conflicts = 0
        for line in out.split("\0"):
            match line[:2]:
                case "# ":
                    key, _, value = line[2:].partition(" ")
                    headers[key] = value
                case "1 ":
                    staged += line[2] != "."
                    unstaged += line[3] != "."
                case "u ":
                    conflicts += 1
                case "? ":
                    untracked += 1

        oid, branch = headers.get("branch.oid", "(initial)"), headers.get("branch.head")
        ahead_behind = re.fullmatch(r"\+(\d+) -(\d+)", headers.get("branch.ab", ""))
        return GitInfo(
            branch=None if branch == "(detached)" else branch,
            commit=None if oid == "(initial)" else _last_commit(directory, oid),
            upstream=headers.get("branch.upstream"),
            ahead=int(ahead_behind[1]) if ahead_behind else None,
            behind=int(ahead_behind[2]) if ahead_behind else None,
            status=GitStatus(
                clean=not (staged or unstaged or untracked or conflicts),
                staged=staged,
                unstaged=unstaged,
                untracked=untracked,
                conflicts=conflicts,
            ),
            remotes=_remotes(directory),
        )
    except (GitError, ValueError) as e:
        return GitInfo(error=str(e))
