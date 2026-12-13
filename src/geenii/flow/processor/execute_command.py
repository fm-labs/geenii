import os
import queue
import shlex
import subprocess
import threading
import time
from collections.abc import Callable, Generator
from typing import IO, Any

import pydantic

from geenii.flow.errors import FlowCancelled
from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor

# seconds between checks of the stop flag while waiting for output
_POLL = 0.1


class ExecuteCommandConfig(pydantic.BaseModel):
    command: str | list[str]
    shell: bool = False
    cwd: str | None = None
    env: dict[str, str] | None = None
    stdin: str | None = None
    timeout: float | None = None
    check: bool = False


class ExecuteCommandOutput(pydantic.BaseModel):
    stdout: str
    stderr: str
    rc: int


def run_process(
    args: str | list[str],
    shell: bool = False,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
    timeout: float | None = None,
    check: bool = False,
    should_stop: Callable[[], bool] | None = None,
) -> Generator[StepEvent, None, ExecuteCommandOutput]:
    """
    Run a process to completion. env is merged over the current environment.

    Yields a "stdout" or "stderr" event for each line of output while the
    process runs (without the line ending), and returns the collected output.
    should_stop is polled while waiting (e.g. the step context's `stopping`):
    once it returns True, the process is killed and FlowCancelled raised.
    """
    proc = subprocess.Popen(
        args,
        shell=shell,
        cwd=cwd,
        env={**os.environ, **env} if env else None,
        stdin=subprocess.PIPE if stdin is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lines: queue.Queue[tuple[str, str | None]] = queue.Queue()

    def read(name: str, pipe: IO[str]):
        with pipe:
            for line in iter(pipe.readline, ""):
                lines.put((name, line))
        lines.put((name, None))

    def write(pipe: IO[str], text: str):
        with pipe:
            try:
                pipe.write(text)
            except BrokenPipeError:
                pass

    threads = [
        threading.Thread(target=read, args=("stdout", proc.stdout), daemon=True),
        threading.Thread(target=read, args=("stderr", proc.stderr), daemon=True),
    ]
    if stdin is not None:
        threads.append(threading.Thread(target=write, args=(proc.stdin, stdin), daemon=True))
    for t in threads:
        t.start()

    deadline = time.monotonic() + timeout if timeout is not None else None
    collected: dict[str, list[str]] = {"stdout": [], "stderr": []}
    open_streams = 2
    try:
        while open_streams:
            if should_stop is not None and should_stop():
                raise FlowCancelled(f"Stopped; killed process {proc.pid}")
            remaining = deadline - time.monotonic() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                raise subprocess.TimeoutExpired(args, timeout)
            try:
                name, line = lines.get(timeout=min(remaining, _POLL) if remaining is not None else _POLL)
            except queue.Empty:
                continue
            if line is None:
                open_streams -= 1
                continue
            collected[name].append(line)
            yield StepEvent(name, line.rstrip("\r\n"))
        while True:
            remaining = deadline - time.monotonic() if deadline is not None else None
            try:
                rc = proc.wait(timeout=min(max(remaining, 0), _POLL) if remaining is not None else _POLL)
                break
            except subprocess.TimeoutExpired:
                if remaining is not None and remaining <= _POLL:
                    raise subprocess.TimeoutExpired(args, timeout) from None
                if should_stop is not None and should_stop():
                    raise FlowCancelled(f"Stopped; killed process {proc.pid}") from None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    stdout, stderr = "".join(collected["stdout"]), "".join(collected["stderr"])
    if check and rc != 0:
        raise RuntimeError(f"Command exited with code {rc}: {stderr.strip()}")
    return ExecuteCommandOutput(stdout=stdout, stderr=stderr, rc=rc)


@register_processor("execute_command")
class ExecuteCommandProcessor(FlowProcessor):
    """Runs a command in a subprocess. The flow's env is merged under the step's `env`."""

    config_model = ExecuteCommandConfig
    output_model = ExecuteCommandOutput
    title = "Run command"
    category = "system"
    icon = "terminal"

    def process(self, input_data: Any, ctx: FlowContext) -> Generator[Any, None, ExecuteCommandOutput]:
        c: ExecuteCommandConfig = self.config
        if c.shell:
            args = c.command if isinstance(c.command, str) else shlex.join(c.command)
        else:
            args = shlex.split(c.command) if isinstance(c.command, str) else c.command
        yield StepEvent("log", f"Running {args!r}")
        return (
            yield from run_process(
                args,
                shell=c.shell,
                cwd=c.cwd,
                env={**ctx.env_values(), **(c.env or {})},
                stdin=c.stdin,
                timeout=c.timeout,
                check=c.check,
                should_stop=lambda: ctx.stopping,
            )
        )
