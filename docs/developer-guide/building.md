# Building

This guide covers building Geenii from source: producing distributable
artifacts and building the Docker image. For setting up a development
environment, linting and running the tests, see
[CONTRIBUTING.md](https://github.com/fm-labs/geenii/blob/main/CONTRIBUTING.md#development-setup).

## Prerequisites

- Python 3.14+
- [uv](https://docs.astral.sh/uv/) (package manager and task runner)
- [Docker](https://www.docker.com/) (for image builds)
- [PyInstaller](https://pyinstaller.org/) (bundled as a dev dependency)

```bash
git clone https://github.com/fm-labs/geenii.git
cd geenii
uv sync --group dev
```

## Build targets

### Python wheel

Build a standard wheel with hatchling:

```bash
uv build --wheel
```

Output lands in `dist/`. The wheel is a pure-Python package installable with
`pip install dist/geenii-*.whl`.

The build script `build_wheel.sh` wraps this with cleanup.

### PyInstaller binary (one-dir)

Produces a self-contained directory with a `geenii` executable and all
dependencies bundled. This is the format used inside the Docker image.

```bash
./build_od.sh
```

Output: `dist/geenii/` (directory containing the executable and supporting
files).

The `hooks/` directory contains a PyInstaller hook
(`hook-geenii.provider.py`) for collecting provider subpackages. The
`--copy-metadata fastmcp` flag ensures fastmcp's package metadata is
included.

### PyInstaller binary (one-file)

Produces a single self-contained executable:

```bash
./build_bin.sh
```

Output: `dist/geenii` (single file). Larger startup time than one-dir but
simpler to distribute.

### Build scripts summary

| Script | Method | Output |
|---|---|---|
| `build_wheel.sh` | `uv build --wheel` | `dist/geenii-*.whl` |
| `build_od.sh` | PyInstaller `--onedir` | `dist/geenii/` (directory) |
| `build_bin.sh` | PyInstaller `--onefile` | `dist/geenii` (single binary) |
| `build_image.sh` | `docker build` | `geenii:latest` image |

## Docker image

### Building locally

```bash
./build_image.sh
```

This runs `docker build` using the project `Dockerfile` and tags the image as
`geenii:latest`.

### Dockerfile overview

The image is a two-stage build:

**Stage 1 — builder** (`python:3.14-alpine`):
1. Installs build dependencies (gcc, libffi-dev, etc.) and uv.
2. Copies `pyproject.toml` + `uv.lock` and runs `uv sync --frozen` to
   install Python dependencies.
3. Copies the source and runs `build_od.sh` (PyInstaller one-dir build).

**Stage 2 — runtime** (`python:3.14-alpine`):
1. Installs runtime system packages: bash, curl, git, Node.js, npm/pnpm,
   docker-cli, openssl, openssh-client.
2. Creates a non-root `geenii` user (UID/GID 33311).
3. Copies the PyInstaller output from the builder stage to `/opt/geenii/`
   and symlinks `/usr/bin/geenii`.

```
WORKDIR  /workspace
USER     geenii
CMD      ["geenii", "--help"]
```

The image has no entrypoint, so the command to run starts with `geenii`.

### Running the image

```bash
docker run --rm geenii:latest geenii --version
docker run --rm -v $(pwd)/.geenii:/workspace/.geenii geenii:latest geenii agent "Hello"
```

See the [Docker user guide](../user-guide/docker.md) for volume mounts,
data persistence, and production usage.

## Project entry points

Defined in `pyproject.toml` under `[project.scripts]`:

| Console script | Module | Purpose |
|---|---|---|
| `geenii` | `geenii.cli.main:main` | Main CLI |
| `geenii-daemon` | `geenii.daemon.server:main` | The geenii daemon (process manager, scheduler, supervisor) |
| `geenii-scheduler` | `geenii.scheduler:main` | Alias: runs the daemon with the given scheduler config |
