"""The ssh service (against a fake paramiko client) and the docker service (against a fake docker command)"""

import json
import os
import shutil
import stat
import sys
import time
from pathlib import Path

import pytest

from geenii.flow import Flow
from geenii.flow.service.ssh import SshService

# --- ssh ---


class FakeChannel:
    """Answers exec_command from a table: command -> (stdout, stderr, rc), sent in small pieces"""

    def __init__(self, commands, executed):
        self.commands, self.executed = commands, executed
        self.out = self.err = b""
        self.rc = None
        self.closed = False

    def exec_command(self, command):
        self.executed.append(command)
        for key, (out, err, rc) in self.commands.items():
            if key in command:
                self.out, self.err, self.rc = out.encode(), err.encode(), rc
                return
        self.out, self.err, self.rc = b"", b"command not found\n", 127

    def recv_ready(self):
        return bool(self.out)

    def recv(self, n):
        piece, self.out = self.out[:3], self.out[3:]  # split lines across reads
        return piece

    def recv_stderr_ready(self):
        return bool(self.err)

    def recv_stderr(self, n):
        piece, self.err = self.err, b""
        return piece

    def exit_status_ready(self):
        return self.rc is not None and self.rc != "hang"

    def recv_exit_status(self):
        return self.rc

    def close(self):
        self.closed = True


class _Attrs:
    def __init__(self, path: Path):
        st = path.stat()
        self.filename = path.name
        self.st_size, self.st_mtime, self.st_mode = st.st_size, st.st_mtime, st.st_mode


class FakeSftp:
    """SFTP on a local directory standing in for the remote root"""

    def __init__(self, root: Path):
        self.root = root

    def _p(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def listdir_attr(self, path):
        return [_Attrs(p) for p in sorted(self._p(path).iterdir())]

    def stat(self, path):
        p = self._p(path)
        if not p.exists():
            raise FileNotFoundError(path)
        return _Attrs(p)

    def get(self, remote, local):
        shutil.copyfile(self._p(remote), local)

    def put(self, local, remote):
        shutil.copyfile(local, self._p(remote))
        return _Attrs(self._p(remote))

    def open(self, path, mode):
        return open(self._p(path), mode + "b")

    def mkdir(self, path):
        self._p(path).mkdir()

    def posix_rename(self, a, b):
        os.replace(self._p(a), self._p(b))

    def remove(self, path):
        self._p(path).unlink()

    def rmdir(self, path):
        self._p(path).rmdir()

    def close(self):
        pass


class FakeSshClient:
    root: Path
    commands: dict = {}
    instances: list = []

    def __init__(self):
        self.policy = None
        self.connected = None
        self.executed = []
        self.closed = False
        FakeSshClient.instances.append(self)

    def load_system_host_keys(self):
        pass

    def load_host_keys(self, path):
        self.extra_hosts = path

    def set_missing_host_key_policy(self, policy):
        self.policy = type(policy).__name__

    def connect(self, host, **kwargs):
        self.connected = (host, kwargs)

    def get_transport(self):
        client = self

        class Transport:
            def open_session(self):
                return FakeChannel(client.commands, client.executed)

        return Transport()

    def open_sftp(self):
        return FakeSftp(self.root)

    def close(self):
        self.closed = True


@pytest.fixture
def fake_ssh(monkeypatch, tmp_path):
    remote = tmp_path / "remote"
    remote.mkdir()
    FakeSshClient.root = remote
    FakeSshClient.instances = []
    FakeSshClient.commands = {
        "uptime": ("up 3 days\nload 0.1\n", "", 0),
        "make": ("building\n", "warning: x\nerror: failed\n", 2),
    }
    monkeypatch.setattr(SshService, "client_class", FakeSshClient)
    return remote


SSH = {"box": {"type": "ssh", "config": {"host": "box.example.com", "username": "deploy", "password": "${secrets.PW}"}}}


def _ssh(step_id, method, depends_on=None, **args):
    step = {"id": step_id, "processor": "service_call", "config": {"service": "box", "method": method, "args": args}}
    if depends_on:
        step["depends_on"] = depends_on
    return step


def _run_ssh(steps, events=None, services=SSH):
    flow = Flow("ssh", steps, services=services, secrets={"PW": {}})
    return flow.run(env={"PW": "pw"}, on_event=events.append if events is not None else None)


def test_ssh_run_streams_output(fake_ssh):
    events = []
    result = _run_ssh(
        [
            _ssh("up", "run", command="uptime", cwd="/srv/my app", env={"MODE": "a b"}),
            {**_ssh("make", "run", command=["make", "all"]), "on_error": "continue"},
            _ssh("nocheck", "run", command="make", check=False),
        ],
        events,
    )
    assert result.get("up").output == {"stdout": "up 3 days\nload 0.1\n", "stderr": "", "rc": 0}
    assert "exited with code 2: warning: x | error: failed" in result.get("make").error
    assert result.get("nocheck").output["rc"] == 2
    client = FakeSshClient.instances[0]
    assert "cd '/srv/my app' && export MODE='a b'; uptime" in client.executed
    assert "make all" in client.executed
    assert client.connected == ("box.example.com", client.connected[1])
    assert client.connected[1]["username"] == "deploy" and client.connected[1]["password"] == "pw"
    assert client.policy == "RejectPolicy" and client.closed
    lines = [(e.type, e.data) for e in events if e.step_id == "up" and e.type in ("step.stdout", "step.stderr")]
    assert lines == [("step.stdout", "up 3 days"), ("step.stdout", "load 0.1")]


def test_ssh_accept_unknown_hosts(fake_ssh):
    services = {"box": {"type": "ssh", "config": {"host": "h", "unknown_hosts": "accept"}}}
    _run_ssh([_ssh("up", "run", command="uptime")], services=services)
    assert FakeSshClient.instances[0].policy == "AutoAddPolicy"


def test_ssh_sftp_files(fake_ssh, tmp_path):
    local = tmp_path / "local.txt"
    local.write_text("payload")
    (fake_ssh / "srv").mkdir()
    (fake_ssh / "srv" / "a.log").write_text("log")
    (fake_ssh / "srv" / ".hidden").write_text("x")
    result = _run_ssh(
        [
            _ssh("put", "put", local=str(local), remote="/srv/new/dir/"),
            _ssh("ls", "list_dir", "put", path="/srv"),
            _ssh("logs", "list_dir", "ls", path="/srv", pattern="*.log"),
            _ssh("write", "write_text", "logs", path="/srv/conf/app.ini", text="x=1\n"),
            _ssh("read", "read_text", "write", path="/srv/conf/app.ini"),
            _ssh("rename", "rename", "read", source="/srv/conf/app.ini", target="/srv/conf/app.old"),
            _ssh("info", "file_info", "rename", path="/srv/conf/app.old"),
            _ssh("missing", "file_info", "info", path="/srv/nope"),
            _ssh("get", "get", "missing", remote="/srv/a.log", local=str(tmp_path / "down") + "/"),
            _ssh("del", "delete", "get", path="/srv/a.log"),
            _ssh("del2", "delete", "del", path="/srv/a.log", missing_ok=True),
            _ssh("mkdir", "mkdir", "del2", path="/srv/x/y"),
        ]
    )
    assert result.status == "success", [r.error for r in result.results.values() if r.error]
    assert (fake_ssh / "srv" / "new" / "dir" / "local.txt").read_text() == "payload"
    assert [e["name"] for e in result.get("ls").output] == ["a.log", "new"]
    assert result.get("ls").output[1]["is_dir"] is True
    assert [e["path"] for e in result.get("logs").output] == ["/srv/a.log"]
    assert result.get("read").output == "x=1\n"
    assert result.get("info").output["size"] == 4
    assert result.get("missing").output is None
    assert (tmp_path / "down").read_text() == "log"  # no such dir: "down" is the file name
    assert (result.get("del").output, result.get("del2").output) == (True, False)
    assert (fake_ssh / "srv" / "x" / "y").is_dir()


def test_ssh_run_cancel_on_step_timeout(fake_ssh):
    FakeSshClient.commands = {"sleep": ("", "", "hang")}
    start = time.monotonic()
    result = _run_ssh([{**_ssh("s", "run", command="sleep 100"), "timeout": 0.3}])
    assert result.get("s").status == "failed"
    assert time.monotonic() - start < 3


# --- docker ---

FAKE_DOCKER = """\
#!{python}
import json, sys, os
args = sys.argv[1:]
with open({log!r}, "a") as f:
    f.write(json.dumps({{"args": args, "stdin": None if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read(),
                         "host": os.environ.get("DOCKER_HOST")}}) + "\\n")
if "--context" in args:
    i = args.index("--context"); args = args[:i] + args[i + 2:]
cmd = args[0]
if cmd == "build":
    print("#1 [internal] load build definition")
    print("#2 DONE", file=sys.stderr)
    open(args[args.index("--iidfile") + 1], "w").write("sha256:abc123")
elif cmd == "images":
    print(json.dumps({{"Repository": "myapp", "Tag": "1.0"}}))
    print(json.dumps({{"Repository": "myapp", "Tag": "latest"}}))
elif cmd == "inspect":
    print(json.dumps([{{"Id": "sha256:abc123", "Config": {{}}}}]))
elif cmd == "run" and "-d" in args:
    print("c0ffee")
elif cmd == "run":
    print("hello from container")
    sys.exit(3 if "fail" in args else 0)
elif cmd == "push":
    print("pushed"); sys.exit(1 if "denied" in args[-1] else 0)
"""


@pytest.fixture
def fake_docker(tmp_path):
    log = tmp_path / "docker.log"
    script = tmp_path / "docker"
    script.write_text(FAKE_DOCKER.format(python=sys.executable, log=str(log)))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return str(script), calls


def _docker(step_id, method, depends_on=None, **args):
    step = {"id": step_id, "processor": "service_call", "config": {"service": "docker", "method": method, "args": args}}
    if depends_on:
        step["depends_on"] = depends_on
    return step


def test_docker_build_tag_push_images(fake_docker):
    binary, calls = fake_docker
    events = []
    services = {"docker": {"type": "docker", "config": {"binary": binary, "context": "remote", "host": "ssh://u@h"}}}
    flow = Flow(
        "d",
        [
            _docker(
                "build", "build", context="./app", tags=["myapp:1.0"], build_args={"V": "1"}, platform="linux/amd64"
            ),
            _docker("tag", "tag", "build", source="myapp:1.0", target="myapp:latest"),
            _docker("push", "push", "tag", image="myapp:latest"),
            _docker("images", "images", "push", reference="myapp"),
            _docker("inspect", "inspect", "images", name="myapp:1.0"),
            {**_docker("denied", "push", "inspect", image="denied/app"), "on_error": "continue"},
        ],
        services=services,
    )
    result = flow.run(on_event=events.append)
    assert result.get("build").output == {"image_id": "sha256:abc123", "tags": ["myapp:1.0"]}
    assert result.get("images").output == [
        {"Repository": "myapp", "Tag": "1.0"},
        {"Repository": "myapp", "Tag": "latest"},
    ]
    assert result.get("inspect").output["Id"] == "sha256:abc123"
    assert "docker push exited with code 1" in result.get("denied").error
    build_args = calls()[0]["args"]
    assert build_args[:2] == ["--context", "remote"]
    assert build_args[-1] == "./app"
    assert ["-t", "myapp:1.0"] == build_args[build_args.index("-t") : build_args.index("-t") + 2]
    assert "--build-arg" in build_args and "V=1" in build_args and "--progress" in build_args
    assert calls()[0]["host"] == "ssh://u@h"
    lines = [(e.type, e.data) for e in events if e.step_id == "build" and e.type in ("step.stdout", "step.stderr")]
    # the two pipes are read separately: their relative order isn't fixed
    assert sorted(lines) == [("step.stderr", "#2 DONE"), ("step.stdout", "#1 [internal] load build definition")]


def test_docker_run_and_login(fake_docker):
    binary, calls = fake_docker
    services = {"docker": {"type": "docker", "config": {"binary": binary}}}
    flow = Flow(
        "d",
        [
            _docker("run", "run", image="alpine", command="echo 'hello there'", env={"A": "1"}, volumes=["/tmp:/data:ro"], ports=["8080:80"]),
            _docker("bg", "run", "run", image="nginx", detach=True, name="web"),
            {**_docker("fail", "run", "bg", image="alpine", command=["fail"]), "on_error": "continue"},
            _docker("nocheck", "run", "fail", image="alpine", command=["fail"], check=False),
            _docker("login", "login", "nocheck", registry="ghcr.io", username="me", password="${secrets.REG}"),
            {**_docker("inject", "pull", "login", image="--privileged"), "on_error": "continue"},
        ],
        services=services,
        secrets={"REG": {}},
    )  # fmt: skip
    result = flow.run(env={"REG": "s3cret"})
    assert result.get("run").output["stdout"] == "hello from container\n"
    run_args = calls()[0]["args"]
    assert run_args == [
        "run",
        "--rm",
        "-e",
        "A=1",
        "-v",
        "/tmp:/data:ro",
        "-p",
        "8080:80",
        "alpine",
        "echo",
        "hello there",
    ]
    assert result.get("bg").output == {"container_id": "c0ffee"}
    assert calls()[1]["args"][:2] == ["run", "-d"]
    assert "exited with code 3" in result.get("fail").error
    assert result.get("nocheck").output["rc"] == 3
    login = next(c for c in calls() if c["args"][0] == "login")
    assert login["args"] == ["login", "ghcr.io", "-u", "me", "--password-stdin"]
    assert login["stdin"] == "s3cret"
    assert "Invalid image" in result.get("inject").error


def test_docker_missing_binary():
    flow = Flow(
        "d",
        [_docker("v", "images")],
        services={"docker": {"type": "docker", "config": {"binary": "/nonexistent/docker"}}},
    )
    assert "No such file" in flow.run().get("v").error


def test_service_call_drains_generators_outside_flows(fake_docker):
    from geenii.flow.service.docker import DockerService

    binary, _ = fake_docker
    service = DockerService({"binary": binary})
    assert service.call("run", {"image": "alpine"})["stdout"] == "hello from container\n"
