import fnmatch
import posixpath
import shlex
import stat
import time
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Literal

import pydantic

from geenii.flow.errors import FlowCancelled
from geenii.flow.events import StepEvent
from geenii.flow.service.base import FlowService, register_service, service_method

_CHUNK = 32768
_POLL = 0.05


class SshServiceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    host: str
    port: int = 22
    username: str | None = pydantic.Field(None, description="Default: your local user name")
    password: str | None = pydantic.Field(
        None, description="Use ${secrets.SSH_PASSWORD}; keys and the agent are tried too"
    )
    key_file: str | None = pydantic.Field(None, description="A private key file (default: ~/.ssh keys and the agent)")
    key_passphrase: str | None = pydantic.Field(None, description="Use ${secrets.SSH_KEY_PASSPHRASE}")
    unknown_hosts: Literal["reject", "accept"] = pydantic.Field(
        "reject",
        description="A host not in ~/.ssh/known_hosts: reject (safe), or accept without checking its key",
    )
    known_hosts_file: str | None = pydantic.Field(None, description="Extra known_hosts file")
    timeout: float = pydantic.Field(30.0, description="Seconds to connect")


def _require_paramiko():
    try:
        import paramiko
    except ImportError:
        raise RuntimeError(
            "The ssh service needs the paramiko package: uv sync --extra ssh (or pip install paramiko)"
        ) from None
    return paramiko


class _Lines:
    """Splits received bytes into lines (keeps a partial last line until more arrives)"""

    def __init__(self):
        self.buf = b""
        self.all: list[str] = []

    def feed(self, data: bytes) -> list[str]:
        self.buf += data
        *lines, self.buf = self.buf.split(b"\n")
        out = [line.decode(errors="replace").rstrip("\r") for line in lines]
        self.all.extend(out)
        return out

    def flush(self) -> list[str]:
        if not self.buf:
            return []
        line, self.buf = self.buf.decode(errors="replace").rstrip("\r"), b""
        self.all.append(line)
        return [line]

    def text(self) -> str:
        return "".join(f"{line}\n" for line in self.all)


def _entry(path: str, attrs: Any) -> dict:
    is_dir = stat.S_ISDIR(attrs.st_mode or 0)
    return {
        "path": path,
        "name": posixpath.basename(path) or path,
        "size": 0 if is_dir else attrs.st_size,
        "modified": datetime.fromtimestamp(attrs.st_mtime or 0, UTC).isoformat(),
        "is_dir": is_dir,
        "mode": stat.filemode(attrs.st_mode or 0),
    }


@register_service("ssh")
class SshService(FlowService):
    """
    A remote host over SSH: run commands (output streams into the step) and transfer files
    with SFTP. Host keys are checked against ~/.ssh/known_hosts. Needs the paramiko package.
    """

    config_model = SshServiceConfig
    title = "SSH / SFTP"
    category = "network"
    icon = "server"
    thread_safe = False  # one connection, one SFTP session

    # override in tests: a paramiko.SSHClient-like class
    client_class: ClassVar[type | None] = None

    def open(self):
        c: SshServiceConfig = self.config
        paramiko = _require_paramiko()
        self.client = (self.client_class or paramiko.SSHClient)()
        self.client.load_system_host_keys()
        if c.known_hosts_file:
            self.client.load_host_keys(str(Path(c.known_hosts_file).expanduser()))
        policy = paramiko.AutoAddPolicy() if c.unknown_hosts == "accept" else paramiko.RejectPolicy()
        self.client.set_missing_host_key_policy(policy)
        self.client.connect(
            c.host,
            port=c.port,
            username=c.username,
            password=c.password,
            key_filename=str(Path(c.key_file).expanduser()) if c.key_file else None,
            passphrase=c.key_passphrase,
            timeout=c.timeout,
        )
        self._sftp = None

    def close(self):
        sftp = getattr(self, "_sftp", None)
        if sftp is not None:
            sftp.close()
        client = getattr(self, "client", None)
        if client is not None:
            client.close()
            self.client = None

    def values(self) -> dict:
        return {"host": self.config.host, "port": self.config.port, "username": self.config.username}

    @property
    def sftp(self):
        if self._sftp is None:
            self._sftp = self.client.open_sftp()
        return self._sftp

    # --- commands ---

    @service_method
    def run(
        self,
        command: str | list[str],
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        check: bool = True,
        timeout: float | None = None,
    ) -> Generator[StepEvent, None, dict]:
        """
        Run a command on the host (through its login shell); stdout and stderr stream into the step.
        Returns {stdout, stderr, rc}; with check (the default) a non-zero exit code fails the step.
        """
        text = command if isinstance(command, str) else shlex.join(command)
        if env:
            text = "export " + " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items()) + "; " + text
        if cwd:
            text = f"cd {shlex.quote(cwd)} && {text}"
        chan = self.client.get_transport().open_session()
        try:
            chan.exec_command(text)
            out, err = _Lines(), _Lines()
            deadline = time.monotonic() + timeout if timeout is not None else None
            while True:
                got = False
                while chan.recv_ready():
                    got = True
                    for line in out.feed(chan.recv(_CHUNK)):
                        yield StepEvent("stdout", line)
                while chan.recv_stderr_ready():
                    got = True
                    for line in err.feed(chan.recv_stderr(_CHUNK)):
                        yield StepEvent("stderr", line)
                if not got and chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                    break
                if self.stopping:
                    raise FlowCancelled("Stopped; closed the remote command")
                if deadline is not None and time.monotonic() > deadline:
                    raise TimeoutError(f"Remote command timed out after {timeout:g}s")
                if not got:
                    time.sleep(_POLL)
            for line in out.flush():
                yield StepEvent("stdout", line)
            for line in err.flush():
                yield StepEvent("stderr", line)
            rc = chan.recv_exit_status()
        finally:
            chan.close()
        if check and rc != 0:
            tail = err.text().strip().splitlines()[-5:]
            raise RuntimeError(f"Remote command exited with code {rc}" + (": " + " | ".join(tail) if tail else ""))
        return {"stdout": out.text(), "stderr": err.text(), "rc": rc}

    # --- files (SFTP) ---

    @service_method
    def list_dir(self, path: str = ".", pattern: str | None = None, include_hidden: bool = False) -> list[dict]:
        """Files and directories in a remote directory (pattern: a glob on the name), sorted by name"""
        entries = []
        for attrs in self.sftp.listdir_attr(path):
            name = attrs.filename
            if not include_hidden and name.startswith("."):
                continue
            if pattern and not fnmatch.fnmatch(name, pattern):
                continue
            entries.append(_entry(posixpath.join(path, name), attrs))
        return sorted(entries, key=lambda e: e["name"])

    @service_method
    def file_info(self, path: str) -> dict | None:
        """A remote file's size, modified time and type; None if it doesn't exist"""
        try:
            return _entry(path, self.sftp.stat(path))
        except FileNotFoundError:
            return None

    @service_method
    def get(self, remote: str, local: str) -> dict:
        """Download a file; `local` may be a directory"""
        target = Path(local).expanduser().resolve()
        if target.is_dir():
            target = target / posixpath.basename(remote)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.sftp.get(remote, str(target))
        return {"remote": remote, "path": str(target), "size": target.stat().st_size}

    @service_method
    def put(self, local: str, remote: str, mkdirs: bool = True) -> dict:
        """Upload a file; a `remote` ending in '/' is a directory to put it in"""
        source = Path(local).expanduser().resolve()
        if remote.endswith("/"):
            remote = remote + source.name
        if mkdirs:
            self._makedirs(posixpath.dirname(remote))
        attrs = self.sftp.put(str(source), remote)
        return {"remote": remote, "size": getattr(attrs, "st_size", source.stat().st_size)}

    @service_method
    def read_text(self, path: str, encoding: str = "utf-8") -> str:
        """A remote text file's content"""
        with self.sftp.open(path, "r") as f:
            return f.read().decode(encoding)

    @service_method
    def write_text(self, path: str, text: str, encoding: str = "utf-8", mkdirs: bool = True) -> dict:
        """Write a remote text file (replaces it)"""
        if mkdirs:
            self._makedirs(posixpath.dirname(path))
        data = text.encode(encoding)
        with self.sftp.open(path, "w") as f:
            f.write(data)
        return {"remote": path, "size": len(data)}

    @service_method
    def mkdir(self, path: str, parents: bool = True) -> dict:
        """Make a remote directory (with its parents)"""
        if parents:
            self._makedirs(path)
        else:
            self.sftp.mkdir(path)
        return {"remote": path}

    @service_method
    def rename(self, source: str, target: str) -> dict:
        """Rename or move a remote file (replaces the target if the server supports it)"""
        self.sftp.posix_rename(source, target)
        return {"remote": target}

    @service_method
    def delete(self, path: str, missing_ok: bool = False) -> bool:
        """Delete a remote file or empty directory. True if it existed."""
        try:
            attrs = self.sftp.stat(path)
        except FileNotFoundError:
            if missing_ok:
                return False
            raise
        if stat.S_ISDIR(attrs.st_mode or 0):
            self.sftp.rmdir(path)
        else:
            self.sftp.remove(path)
        return True

    def _makedirs(self, path: str):
        if not path or path in ("/", "."):
            return
        try:
            self.sftp.stat(path)
            return
        except FileNotFoundError:
            pass
        self._makedirs(posixpath.dirname(path))
        self.sftp.mkdir(path)
