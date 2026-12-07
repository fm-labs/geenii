# Sandbox

The sandbox provides Docker-based isolation for executing untrusted code
generated or requested by agents. Instead of running commands directly on the
host (as the `bash` and `python` tools do), sandboxed execution confines code inside a
short-lived container with restricted capabilities, resource limits, and
optional network isolation.

## Motivation

Agents equipped with code-execution tools (`bash`, `python`) can run arbitrary
commands on the host machine. The HITL controller gates execution with an
approval step, but in autonomous or scheduled runs no human is present. The
sandbox provides a defence-in-depth layer: even if a tool call is approved
(or auto-approved), the code runs inside a container that limits what damage
it can do.

## How it works

`geenii/sandbox.py` has one class per runtime, all based on the abstract
`Sandbox` class:

| Class | Runtime | Runs |
|---|---|---|
| `PythonSandbox` | `python` | `python3 <script_name> [script_args...]` |
| `BashSandbox` | `bash` | `bash -c <shell_command>`, or `bash <script_name> [script_args...]` |
| `NodeJsSandbox` | `node` | `node <script_name> [script_args...]` |

A sandbox is used in two steps:

1. **`build()`** — generates the runtime's Dockerfile (`dockerlines()`) and
   builds the image with `build_sandbox_image()`.
2. **`run()`** — starts a one-shot container of that image with the full set
   of security constraints and runs the runtime's `command()`.

```
app_dir (host)
  │
  ├─ sandbox.build()
  │    ├─ dockerlines(): Dockerfile for the runtime (python / node / bash)
  │    │    └─ dependencies (requirements.txt, pyproject.toml + uv.lock, package.json)
  │    └─ build_sandbox_image() → docker build → image "geenii-sandbox-<sandbox_id>"
  │
  └─ sandbox.run()
       ├─ docker run --rm --name geenii-sandbox-<sandbox_id>
       │    ├─ mount app_dir as /app:ro (read-only, working directory)
       │    ├─ tmpfs at /tmp            (writable scratch space)
       │    ├─ --read-only root filesystem
       │    ├─ --user nobody
       │    ├─ --network <mode>
       │    ├─ resource limits (cpu, memory, pids)
       │    ├─ --cap-drop ALL (+ --cap-add)
       │    └─ command() of the runtime
       └─ returns (exit_code, stdout, stderr)
```

The image is rebuilt on every `build()`; Docker's layer cache keeps that fast
when nothing changed. The generated Dockerfile is written to
`$GEENII_CACHE_DIR/sandboxes/<sandbox_id>/Dockerfile`.

## Security model

Every container is launched with the following hardening by default:

| Control | Default | Purpose |
|---|---|---|
| **Filesystem** | `--read-only` root; app mounted `:ro`; tmpfs at `/tmp` | Prevent persistent writes to the host or the container image |
| **User** | `--user nobody` | No root inside the container |
| **Capabilities** | `--cap-drop ALL` | Drop all Linux capabilities; add back selectively via `cap_add` |
| **Network** | `--network none` | No network access; override with `bridge` or `host` when needed |
| **CPU** | `--cpus 0.5` | Limit to 50 % of one core |
| **Memory** | `--memory 256m`, `--memory-swap 256m` | Hard memory cap, no swap overshoot |
| **PIDs** | `--pids-limit 100` | Prevent fork bombs |
| **Timeout** | `subprocess` timeout (default 30 s) | Abort the run if it takes too long; the container is then removed with `docker rm -f` |
| **Host access** | `--add-host host.docker.internal:host-gateway` | Lets the container reach services on the host, when the network mode allows it |
| **Environment** | `-e NAME` (values from docker's own environment) | Values don't show in the `docker run` arguments, the process list or the debug log |

These defaults are deliberately restrictive. Callers can relax individual
constraints through function parameters when the use case demands it (e.g.
`network_mode="bridge"` for a skill that needs to call an API).

## Supported runtimes

| Runtime | Base image | Dependency handling |
|---|---|---|
| `python` | `python:3.14-alpine` | `requirements.txt` via pip; `pyproject.toml` + `uv.lock` via uv |
| `node` | `node:22-alpine` | `package.json` via `npm ci`, or `npm install` without a lock file |
| `bash` | `bash:latest` | None |

## API

### `Sandbox`

The base class holds the container settings. All runtime classes accept them
as keyword arguments:

```python
Sandbox(
    app_dir: str,                       # host directory with the code; must exist
    mounts: list[str] | None = None,    # additional "host:container[:ro]" volumes
    network_mode: "none" | "bridge" | "host" = "none",
    cap_add: list[str] | None = None,   # capabilities to re-add
    cpu_limit: float = 0.5,
    mem_limit: str = "256m",
    pid_limit: int = 100,
    timeout: int = 30,                  # seconds, for run()
    env: dict | None = None,            # env vars for the build and the container
    sandbox_id: str | None = None,      # names the image and container; default: a random UUID
)
```

| Method | Does |
|---|---|
| `build()` | Builds the image (timeout: 1 hour). Raises `ValueError` if the build fails |
| `run() -> tuple[int, str, str]` | Runs the container and returns `(exit_code, stdout, stderr)`. The exit code is `-1` if the run timed out or docker couldn't be started. Raises `ValueError` if `build()` wasn't called |
| `dockerlines() -> str` | Abstract: the Dockerfile of the runtime |
| `command() -> str \| list[str]` | Abstract: the command run in the container |

Runs with the same `sandbox_id` share one container name, so they can't run
at the same time.

### Runtime classes

```python
PythonSandbox(app_dir, script_name="main.py", script_args=None, **kwargs)
NodeJsSandbox(app_dir, script_name="index.js", script_args=None, **kwargs)
BashSandbox(app_dir, shell_command=None, script_name=None, script_args=None, **kwargs)
```

- `PythonSandbox` derives its default `sandbox_id` from `app_dir` (path
  separators replaced by `-`, lowercased) instead of a random UUID.
- `BashSandbox` needs exactly one of `shell_command` and `script_name`.

### `build_sandbox_image`

```python
build_sandbox_image(
    sandbox_id: str,
    app_dir: str,                  # the docker build context
    env: dict | None = None,       # environment of the docker build command
    dockerlines: str | None = None,  # Dockerfile content (required)
) -> str                           # the image name, "geenii-sandbox-<sandbox_id>"
```

### `run_docker_subprocess`

Low-level helper that runs a command list via `subprocess.run` with a timeout,
adding `env` to the current environment. Returns `(-1, "", <message>)` on a
timeout or error. The build and run steps use it.

```python
run_docker_subprocess(
    command: list[str],
    timeout: int = 30,
    env: dict | None = None,
) -> tuple[int, str, str]
```

## Command line

`geenii sandbox run {python|bash|node} DIR [SCRIPT]` builds and runs a
sandbox from the shell, with the limits above as options. `geenii sandbox
list` and `rm` manage the images. See [geenii sandbox](../cli-reference/sandbox.md).

## Standalone use

```python
from geenii.sandbox import PythonSandbox

sandbox = PythonSandbox(
    app_dir="/path/to/my-skill",
    script_name="scripts/fetch_data.py",
    script_args=["--format", "json"],
    network_mode="bridge",
    timeout=60,
    env={"API_KEY": "..."},
    sandbox_id="my-skill",
)
sandbox.build()
rc, stdout, stderr = sandbox.run()
print(stdout if rc == 0 else stderr)
```

## Limitations

- Agents can't use the sandbox yet: `SandboxTool` (`geenii/tool/sandbox.py`)
  runs a command in a sandbox of the current skill's directory, but it isn't
  registered as a tool. The `bash` and `python` tools run on the host.
- The sandbox limits can only be set per call; there are no agent or user
  settings for them.
