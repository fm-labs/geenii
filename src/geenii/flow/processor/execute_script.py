import json
import shutil
import sys
import textwrap
from collections.abc import Generator
from typing import Any

import pydantic

from geenii.flow.flow import FlowContext, FlowProcessor, StepEvent, register_processor
from geenii.flow.processor.execute_command import run_process


class ExecuteScriptConfig(pydantic.BaseModel):
    script: str
    args: list[str] = []
    cwd: str | None = None
    env: dict[str, str] | None = None
    timeout: float | None = None
    check: bool = True
    json_output: bool = False
    python: str | None = pydantic.Field(
        None,
        description="Python interpreter to run the script with "
        "(default: the current interpreter, or python3 from PATH in a frozen geenii build)",
    )


class ExecuteScriptOutput(pydantic.BaseModel):
    stdout: str
    stderr: str
    rc: int
    result: Any = None


def is_frozen() -> bool:
    """True in a Nuitka or PyInstaller build, where sys.executable is the geenii binary"""
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def default_python() -> str:
    if not is_frozen():
        return sys.executable
    python = shutil.which("python3") or shutil.which("python")
    if not python:
        raise RuntimeError("No Python interpreter found on PATH; set the step's `python` option")
    return python


@register_processor("execute_script")
class ExecuteScriptProcessor(FlowProcessor):
    """
    Runs a Python script in a separate interpreter process.

    The step input is passed as JSON on stdin. With json_output, stdout is
    parsed as JSON into `result`. The flow's env is merged under the step's `env`.
    """

    config_model = ExecuteScriptConfig
    output_model = ExecuteScriptOutput
    title = "Run Python script"
    category = "system"
    icon = "code"

    def process(self, input_data: Any, ctx: FlowContext) -> Generator[Any, None, ExecuteScriptOutput]:
        c: ExecuteScriptConfig = self.config
        python = c.python or default_python()
        yield StepEvent("log", f"Running script with {python}")
        out = yield from run_process(
            # -u: unbuffered, so output is streamed while the script runs
            [python, "-u", "-c", textwrap.dedent(c.script), *c.args],
            cwd=c.cwd,
            env={**ctx.env_values(), **(c.env or {})},
            stdin=json.dumps(input_data, default=str),
            timeout=c.timeout,
            check=c.check,
            should_stop=lambda: ctx.stopping,
        )
        result = json.loads(out.stdout) if c.json_output and out.rc == 0 else None
        return ExecuteScriptOutput(**out.model_dump(), result=result)
