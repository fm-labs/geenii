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

`geenii/sandbox.py` exposes two main entry points:

1. **`build_sandbox_container()`** — generates a Dockerfile on the fly for the
   chosen runtime, builds a Docker image, and returns the image name.
2. **`run_docker_sandbox_python()`** — builds the container (if needed), then
   runs a script inside it with the full set of security constraints applied.

The lifecycle of a sandboxed execution is:

```
app_dir (host)
  │
  ├─ build_sandbox_container()
  │    ├─ generate Dockerfile for runtime (python / node / bash)
  │    ├─ install deps (requirements.txt or pyproject.toml via uv)
  │    └─ docker build → image "geenii-sandbox-<runtime>-<id>"
  │
  └─ run_docker_sandbox_python()
       ├─ docker run --rm  (one-shot, container removed after exit)
       │    ├─ mount app_dir as /app:ro  (read-only)
       │    ├─ mount tmpfs at /tmp       (writable scratch space)
       │    ├─ --read-only root filesystem
       │    ├─ --user nobody
       │    ├─ --network <mode>
       │    ├─ resource limits (cpu, memory, pids)
       │    ├─ --cap-drop ALL
       │    └─ python3 <script> [args...]
       └─ returns (exit_code, stdout, stderr)
```

Dockerfiles are cached in `$GEENII_CACHE_DIR/sandboxes/`.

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
| **Timeout** | `subprocess` timeout (default 30 s) | Kill the container if it runs too long |

These defaults are deliberately restrictive. Callers can relax individual
constraints through function parameters when the use case demands it (e.g.
`network_mode="bridge"` for a skill that needs to call an API).

## Supported runtimes

`build_sandbox_container()` accepts a `runtime` argument:

| Runtime | Base image | Dependency handling |
|---|---|---|
| `python` | `python:3.14-alpine` | `requirements.txt` via pip; `pyproject.toml` + `uv.lock` via uv |
| `node` | `node:latest` | None |
| `bash` | `bash:latest` | None |

## API

### `build_sandbox_container`

```python
build_sandbox_container(
    sandbox_id: str,       # unique identifier for caching the image
    app_dir: str,          # host directory containing the code + deps
    env: dict | None,      # extra env vars for the build
    runtime: str = "bash", # "python", "node", or "bash"
) -> str                   # returns the Docker image name
```

### `run_docker_sandbox_python`

```python
run_docker_sandbox_python(
    app_dir: str,                       # host directory with the script
    script_name: str = "main.py",       # script to execute
    script_args: list[str] = None,      # arguments passed to the script
    mounts: list[str] = None,           # additional "host:container" mounts
    network_mode: "none"|"bridge"|"host" = "none",
    cap_add: list[str] = None,          # capabilities to re-add
    cpu_limit: float = 0.5,
    mem_limit: str = "256m",
    pid_limit: int = 100,
    timeout: int = 30,                  # seconds
    env: dict | None = None,            # env vars passed into the container
    sandbox_id: str = None,             # defaults to a slug of app_dir
) -> tuple[int, str, str]              # (exit_code, stdout, stderr)
```

### `run_docker_subprocess`

Low-level helper that runs any command list via `subprocess.run` with a
timeout. The build and run functions use it.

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

Use `run_docker_sandbox_python` from your own code:

```python
from geenii.sandbox import run_docker_sandbox_python

rc, stdout, stderr = run_docker_sandbox_python(
    app_dir="/path/to/my-skill",
    script_name="scripts/fetch_data.py",
    script_args=["--format", "json"],
    network_mode="bridge",
    timeout=60,
    env={"API_KEY": "..."},
    sandbox_id="my-skill",
)
print(stdout if rc == 0 else stderr)
```

## Limitations

- Agents can't use the sandbox: there is no sandbox tool, and the `bash` and
  `python` tools run on the host.
- There is no Python function to run a Node sandbox; use
  `geenii sandbox run node`.
- The sandbox limits can only be set per call; there are no agent or user
  settings for them.
