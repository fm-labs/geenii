import json
import shlex
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pydantic

from geenii.flow.events import StepEvent
from geenii.flow.service.base import FlowService, register_service, service_method


class DockerServiceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    binary: str = pydantic.Field("docker", description="The docker command (or a compatible one, e.g. podman)")
    context: str | None = pydantic.Field(None, description="A docker context to use (docker context ls)")
    host: str | None = pydantic.Field(None, description="DOCKER_HOST, e.g. ssh://user@host or tcp://host:2376")
    timeout: float | None = pydantic.Field(None, description="Default seconds a command may take")


def _positional(value: str, what: str) -> str:
    """A positional argument must not look like an option (no argument injection)"""
    value = str(value)
    if not value or value.startswith("-"):
        raise ValueError(f"Invalid {what}: {value!r}")
    return value


def _json_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


@register_service("docker")
class DockerService(FlowService):
    """
    Builds, pushes, pulls and runs images through the docker command line. Output of long
    commands (build, push, pull, run) streams into the step.
    """

    config_model = DockerServiceConfig
    title = "Docker"
    category = "system"
    icon = "container"

    def values(self) -> dict:
        return {"context": self.config.context, "host": self.config.host}

    def _env(self) -> dict[str, str] | None:
        return {"DOCKER_HOST": self.config.host} if self.config.host else None

    def _cmd(self, args: list[str]) -> list[str]:
        base = [self.config.binary]
        if self.config.context:
            base += ["--context", self.config.context]
        return base + [str(a) for a in args]

    def _stream(
        self, args: list[str], stdin: str | None = None, check: bool = True, timeout: float | None = None
    ) -> Generator[StepEvent, None, dict]:
        from geenii.flow.processor.execute_command import run_process  # not at the top: import cycle

        cmd = self._cmd(args)
        yield StepEvent("log", "$ " + shlex.join(cmd))
        result = yield from run_process(
            cmd,
            env=self._env(),
            stdin=stdin,
            timeout=timeout if timeout is not None else self.config.timeout,
            should_stop=lambda: self.stopping,
        )
        if check and result.rc != 0:
            tail = result.stderr.strip().splitlines()[-5:]
            raise RuntimeError(
                f"docker {args[0]} exited with code {result.rc}" + (": " + " | ".join(tail) if tail else "")
            )
        return {"stdout": result.stdout, "stderr": result.stderr, "rc": result.rc}

    def _capture(self, args: list[str], check: bool = True, stdin: str | None = None) -> dict:
        gen = self._stream(args, stdin=stdin, check=check)
        try:
            while True:
                next(gen)
        except StopIteration as done:
            return done.value

    # --- images ---

    @service_method
    def build(
        self,
        context: str = ".",
        tags: str | list[str] | None = None,
        dockerfile: str | None = None,
        build_args: dict[str, str] | None = None,
        target: str | None = None,
        platform: str | None = None,
        labels: dict[str, str] | None = None,
        no_cache: bool = False,
        pull: bool = False,
        progress: str | None = "plain",
        timeout: float | None = None,
    ) -> Generator[StepEvent, None, dict]:
        """Build an image. Returns {image_id, tags}. progress: plain (readable logs), auto, or null."""
        tag_list = [tags] if isinstance(tags, str) else list(tags or [])
        with tempfile.TemporaryDirectory() as tmp:
            iidfile = Path(tmp) / "iid"
            args = ["build", "--iidfile", str(iidfile)]
            if progress:
                args += ["--progress", progress]
            for t in tag_list:
                args += ["-t", _positional(t, "tag")]
            if dockerfile:
                args += ["-f", dockerfile]
            for k, v in (build_args or {}).items():
                args += ["--build-arg", f"{k}={v}"]
            for k, v in (labels or {}).items():
                args += ["--label", f"{k}={v}"]
            if target:
                args += ["--target", target]
            if platform:
                args += ["--platform", platform]
            if no_cache:
                args.append("--no-cache")
            if pull:
                args.append("--pull")
            args.append(_positional(context, "build context"))
            yield from self._stream(args, timeout=timeout)
            image_id = iidfile.read_text().strip() if iidfile.exists() else None
        return {"image_id": image_id, "tags": tag_list}

    @service_method
    def push(self, image: str, timeout: float | None = None) -> Generator[StepEvent, None, dict]:
        """Push an image to its registry"""
        yield from self._stream(["push", _positional(image, "image")], timeout=timeout)
        return {"image": image}

    @service_method
    def pull(
        self, image: str, platform: str | None = None, timeout: float | None = None
    ) -> Generator[StepEvent, None, dict]:
        """Pull an image"""
        args = ["pull"] + (["--platform", platform] if platform else []) + [_positional(image, "image")]
        yield from self._stream(args, timeout=timeout)
        return {"image": image}

    @service_method
    def tag(self, source: str, target: str) -> dict:
        """Tag an image"""
        self._capture(["tag", _positional(source, "image"), _positional(target, "tag")])
        return {"source": source, "target": target}

    @service_method
    def images(self, reference: str | None = None) -> list[dict]:
        """Local images (optionally matching a reference, e.g. myapp or myapp:*)"""
        args = ["images", "--format", "{{json .}}"] + ([_positional(reference, "reference")] if reference else [])
        return _json_lines(self._capture(args)["stdout"])

    @service_method
    def login(self, registry: str, username: str, password: str) -> dict:
        """Log in to a registry (the password is passed on stdin; use ${secrets.NAME})"""
        self._capture(["login", _positional(registry, "registry"), "-u", username, "--password-stdin"], stdin=password)
        return {"registry": registry, "username": username}

    # --- containers ---

    @service_method
    def run(
        self,
        image: str,
        command: str | list[str] | None = None,
        env: dict[str, str] | None = None,
        volumes: list[str] | None = None,
        ports: list[str] | None = None,
        workdir: str | None = None,
        name: str | None = None,
        network: str | None = None,
        user: str | None = None,
        entrypoint: str | None = None,
        platform: str | None = None,
        remove: bool = True,
        detach: bool = False,
        check: bool = True,
        timeout: float | None = None,
    ) -> Generator[StepEvent, None, dict]:
        """
        Run a container. Attached (the default) its output streams into the step and the result
        is {stdout, stderr, rc}; detached the result is {container_id}.
        volumes: "host:container[:ro]"; ports: "8080:80".
        """
        args = ["run"]
        if remove and not detach:
            args.append("--rm")
        if detach:
            args.append("-d")
        for k, v in (env or {}).items():
            args += ["-e", f"{k}={v}"]
        for v in volumes or []:
            args += ["-v", v]
        for p in ports or []:
            args += ["-p", p]
        for flag, value in (
            ("-w", workdir),
            ("--name", name),
            ("--network", network),
            ("-u", user),
            ("--entrypoint", entrypoint),
            ("--platform", platform),
        ):
            if value:
                args += [flag, value]
        args.append(_positional(image, "image"))
        if command:
            args += shlex.split(command) if isinstance(command, str) else list(command)
        result = yield from self._stream(args, check=check, timeout=timeout)
        if detach:
            return {"container_id": result["stdout"].strip()}
        return result

    @service_method
    def ps(self, all: bool = False, filters: dict[str, str] | None = None) -> list[dict]:
        """Containers (running ones, or all); filters e.g. {"name": "web", "status": "exited"}"""
        args = ["ps", "--format", "{{json .}}"] + (["-a"] if all else [])
        for k, v in (filters or {}).items():
            args += ["--filter", f"{k}={v}"]
        return _json_lines(self._capture(args)["stdout"])

    @service_method
    def logs(self, container: str, tail: int | None = 200) -> dict:
        """A container's output: {stdout, stderr}"""
        args = ["logs"] + (["--tail", str(tail)] if tail is not None else []) + [_positional(container, "container")]
        result = self._capture(args)
        return {"stdout": result["stdout"], "stderr": result["stderr"]}

    @service_method
    def stop(self, container: str, timeout: int | None = None) -> dict:
        """Stop a container (timeout: seconds before it is killed)"""
        args = ["stop"] + (["-t", str(timeout)] if timeout is not None else []) + [_positional(container, "container")]
        self._capture(args)
        return {"container": container}

    @service_method
    def remove(self, container: str, force: bool = False) -> dict:
        """Remove a container (force: also a running one)"""
        self._capture(["rm"] + (["-f"] if force else []) + [_positional(container, "container")])
        return {"container": container}

    @service_method
    def inspect(self, name: str) -> Any:
        """Details of an image, container, volume or network (docker inspect)"""
        data = json.loads(self._capture(["inspect", _positional(name, "name")])["stdout"] or "[]")
        return data[0] if len(data) == 1 else data
