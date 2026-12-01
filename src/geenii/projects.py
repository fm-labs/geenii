"""
Projects: directories from the `projects` section of the user settings, and access to their files.

Paths inside a project are relative to the project directory. They are resolved (including symlinks)
before use, and rejected when they lead out of the project directory.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import pydantic

from geenii import config
from geenii.agent.base import DEFAULT_AGENT_SYSTEM_PROMPT
from geenii.agent.registry import AgentSpec
from geenii.mcp_config import MASKED_VALUE, expand_server_config, get_mcp_server_type, read_root_mcp_config
from geenii.skills import SkillSpec

logger = logging.getLogger(__name__)

# Files are passed around in memory, so there is a limit for reading and writing
MAX_FILE_SIZE = 10 * 1024 * 1024

# The umask can only be read by setting it, for the whole process; so not while handling requests in threads
_UMASK = os.umask(0o077)
os.umask(_UMASK)

AGENTS_DIR = ".geenii/agents"
SKILLS_DIR = ".geenii/skills"
MCP_CONFIG_PATH = f".geenii/{config.MCP_CONFIG_FILE}"

# of the default agent
DEFAULT_AGENT_TOOLS = ("read", "write", "bash")
DEFAULT_AGENT_TOOLS_READONLY = ("read",)  # bash could write

# MCP server names that can be part of a tool name
_MCP_SERVER_NAME_PATTERN = re.compile(r"[A-Za-z0-9_-]+")

EntryType = Literal["dir", "file", "other"]


class PathNotAllowedError(Exception):
    """The path leads out of the project directory."""


class ReadonlyError(Exception):
    """The project is readonly."""


class FileTooLargeError(Exception):
    """The file exceeds MAX_FILE_SIZE."""


@dataclass(frozen=True)
class Project:
    path: str  # resolved, absolute
    trusted: bool
    readonly: bool = False

    @property
    def id(self) -> str:
        """Stable, URL-safe id, derived from the path."""
        return hashlib.sha256(os.fsencode(self.path)).hexdigest()[:12]

    @property
    def name(self) -> str:
        return os.path.basename(self.path) or self.path

    @property
    def exists(self) -> bool:
        return os.path.isdir(self.path)

    @property
    def default_agent(self) -> str:
        """The name of the project's default agent. Unique, as directory names of projects may be the same."""
        return f"project-{self.id}"


@dataclass(frozen=True)
class Entry:
    name: str
    path: str  # relative to the project directory
    type: EntryType  # symlinks have the type of their target
    symlink: bool
    size: int | None  # files only
    modified: float  # unix timestamp


@dataclass(frozen=True)
class ProjectAgent:
    """The default agent of the project, or an agent defined in it. If its spec file is invalid, `name` is the file
    name and `error` is set."""

    name: str
    path: str | None  # of the spec file, relative to the project directory; None if it isn't defined in the project
    default: bool = False  # whether it is the default agent, or the agent file that replaces it
    label: str | None = None
    description: str | None = None
    model: str | None = None
    tools: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    mcp_servers: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass(frozen=True)
class ProjectSkill:
    """A skill defined in the project. If its SKILL.md is invalid, `name` is the directory name and `error` is set."""

    name: str
    path: str  # of the SKILL.md, relative to the project directory
    description: str | None = None
    triggers: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass(frozen=True)
class ProjectMcpServer:
    """An MCP server defined in the project. If its entry is invalid, `error` is set. If the whole file is invalid,
    it is the only server, named like the file."""

    name: str
    path: str  # of the mcp.json, relative to the project directory
    type: str | None = None
    url: str | None = None
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)  # values are masked
    headers: dict[str, str] = field(default_factory=dict)  # values are masked
    error: str | None = None


class _McpServerEntry(pydantic.BaseModel):
    """The keys of a mcp.json entry that are shown in a ProjectMcpServer."""

    type: str | None = None
    url: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    headers: dict[str, str] | None = None

    @pydantic.model_validator(mode="after")
    def _has_target(self):
        if not self.command and not self.url:
            raise ValueError("needs either a 'command' or a 'url'")
        return self


def list_projects() -> list[Project]:
    return [
        Project(path=p, trusted=conf.get("trusted") is True, readonly=config.is_project_conf_readonly(conf))
        for p, conf in config.get_projects().items()
    ]


def get_project(project_id: str) -> Project | None:
    return next((p for p in list_projects() if p.id == project_id), None)


def resolve_path(project: Project, path: str) -> Path:
    """The absolute, resolved path of PATH in the project ("" is the project directory itself).

    Raises PathNotAllowedError if it is outside of the project directory, and ValueError if it is invalid.
    """
    if os.path.isabs(path):
        raise ValueError("The path must be relative to the project directory")
    if "\0" in path:
        raise ValueError("The path contains a null byte")
    root = os.path.realpath(project.path)
    target = Path(os.path.realpath(os.path.join(root, path)))
    if not target.is_relative_to(root):
        raise PathNotAllowedError(f"The path '{path}' is outside of the project directory")
    return target


def relative_path(project: Project, target: Path) -> str:
    """TARGET (resolved) relative to the project directory, with forward slashes; "" for the directory itself."""
    rel = target.relative_to(os.path.realpath(project.path)).as_posix()
    return "" if rel == "." else rel


def _printable(name: str) -> str:
    # undecodable bytes in file names are surrogates in a str, which can't be encoded as JSON
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _entry(project: Project, item: os.DirEntry, parent: str) -> Entry:
    path = f"{parent}/{item.name}" if parent else item.name
    symlink = item.is_symlink()
    st = item.stat(follow_symlinks=False)
    if symlink:
        try:
            st = resolve_path(project, path).stat()
        except (PathNotAllowedError, OSError):
            pass  # leads out of the project or is broken: not followed, type "other"
    kind: EntryType = "dir" if stat.S_ISDIR(st.st_mode) else "file" if stat.S_ISREG(st.st_mode) else "other"
    return Entry(
        name=_printable(item.name),
        path=_printable(path),
        type=kind,
        symlink=symlink,
        size=st.st_size if kind == "file" else None,
        modified=st.st_mtime,
    )


def list_dir(project: Project, path: str = "") -> list[Entry]:
    """The contents of a directory in the project (not recursive): directories first, sorted by name."""
    target = resolve_path(project, path)
    parent = relative_path(project, target)
    entries = []
    with os.scandir(target) as items:
        for item in items:
            try:
                entries.append(_entry(project, item, parent))
            except FileNotFoundError:
                continue  # deleted in the meantime
    return sorted(entries, key=lambda e: (e.type != "dir", e.name.lower(), e.name))


def _check_regular_file(target: Path, path: str) -> os.stat_result:
    st = target.stat()
    # checked before opening: opening a FIFO would block, and devices have no end
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"'{path}' is not a file")
    return st


def read_file(project: Project, path: str) -> tuple[bytes, os.stat_result]:
    """The contents of a file in the project."""
    target = resolve_path(project, path)
    _check_regular_file(target, path)
    with open(target, "rb") as f:
        st = os.fstat(f.fileno())
        data = f.read(MAX_FILE_SIZE + 1)
    if len(data) > MAX_FILE_SIZE:
        raise FileTooLargeError(f"'{path}' is larger than {MAX_FILE_SIZE} bytes")
    return data, st


def write_file(project: Project, path: str, data: bytes, create_dirs: bool = False) -> tuple[os.stat_result, bool]:
    """Create or replace a file in the project, atomically. A replaced file keeps its permissions, and
    symlinks stay (their target is written). Returns the file's new stat, and whether it was created.

    Raises FileNotFoundError if the parent directory is missing, unless CREATE_DIRS is set, and ReadonlyError
    if the project, or a project inside of it that contains the file, is readonly.
    """
    if project.readonly:
        raise ReadonlyError(f"Project '{project.path}' is readonly")
    target = resolve_path(project, path)
    if config.is_in_readonly_project(str(target)):
        raise ReadonlyError(f"'{path}' is in a readonly project")
    if len(data) > MAX_FILE_SIZE:
        raise FileTooLargeError(f"The content is larger than {MAX_FILE_SIZE} bytes")
    if path.endswith("/"):
        raise ValueError(f"'{path}' is not a file")
    try:
        mode = stat.S_IMODE(_check_regular_file(target, path).st_mode)
        created = False
        # replacing the file only needs a writable directory, so a read-only file is checked explicitly
        if not os.access(target, os.W_OK):
            raise PermissionError(f"'{path}' is not writable")
    except FileNotFoundError:
        mode = 0o666 & ~_UMASK
        created = True

    if create_dirs:
        target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".geenii-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        os.unlink(tmp)
        raise
    return target.stat(), created


def _list_optional_dir(project: Project, path: str) -> list[Entry]:
    try:
        return list_dir(project, path)
    except FileNotFoundError:
        return []
    except (OSError, PathNotAllowedError) as e:
        logger.warning(f"Could not list '{path}' of project '{project.path}': {e}")
        return []


def default_agent_spec(project: Project) -> AgentSpec | None:
    """The built-in agent that works in the project directory, or None if the project isn't trusted or doesn't exist.
    In a readonly project it can only read files. It has all skills of the project, and its MCP servers, unless the
    project is readonly (their tools could write)."""
    if not project.trusted or not project.exists:
        return None
    name = _printable(project.name)
    tools = DEFAULT_AGENT_TOOLS_READONLY if project.readonly else DEFAULT_AGENT_TOOLS
    context = (
        "PROJECT:\n\n"
        f"You work on the project {json.dumps(name, ensure_ascii=False)}, in the directory "
        f"{json.dumps(_printable(project.path), ensure_ascii=False)}. It is your working directory: relative paths are "
        "relative to it. Stay inside of it, unless the user asks otherwise."
    )
    if project.readonly:
        context += " The project is readonly: you can't change any files."
    return AgentSpec(
        name=project.default_agent,
        label=name,
        description=f"Default agent of the project '{name}': answers questions about its files"
        + ("" if project.readonly else ", and works on them"),
        model=config.DEFAULT_COMPLETION_MODEL,
        system=f"{DEFAULT_AGENT_SYSTEM_PROMPT.strip()}\n\n{context}",
        tools=list(tools),
        skills=list(dict.fromkeys(s.name for s in list_skills(project) if s.error is None)),
        mcp_servers=[] if project.readonly else list(mcp_server_configs(project)),
        scope="project",
        working_dir=project.path,
    )


def is_default_agent_spec(project: Project, spec: AgentSpec) -> bool:
    """Whether it is the built-in default agent of the project, and not an agent file that replaces it."""
    return spec.name == project.default_agent and spec.file_path is None


def get_agent_project(spec: AgentSpec) -> Project | None:
    """The trusted, existing project that an agent belongs to: its default agent (or the agent file that replaces it),
    and the agents defined in it."""
    for project in list_projects():
        if not project.trusted or not project.exists:
            continue
        if spec.name == project.default_agent:
            return project
        if spec.scope == "project" and spec.working_dir and os.path.realpath(spec.working_dir) == project.path:
            return project
    return None


def _project_agent(project: Project, spec: AgentSpec, path: str | None) -> ProjectAgent:
    return ProjectAgent(
        name=spec.name,
        path=path,
        default=spec.name == project.default_agent,
        label=spec.label,
        description=spec.description,
        model=spec.model,
        tools=spec.tools or [],
        skills=spec.skills or [],
        mcp_servers=spec.mcp_servers or [],
    )


def list_agents(project: Project, default_spec: AgentSpec | None = None) -> list[ProjectAgent]:
    """The default agent (if the project has one), followed by the agents defined in the project
    (`.geenii/agents/*.md`), sorted by name; invalid ones have an `error`. `default_spec` is the spec of an agent file
    outside of the project that replaces the default agent; a file in the project takes precedence."""
    agents = []
    for entry in _list_optional_dir(project, AGENTS_DIR):
        if entry.type != "file" or not entry.name.endswith(".md"):
            continue
        try:
            spec = AgentSpec.from_md_file(str(resolve_path(project, entry.path)))
            agent = _project_agent(project, spec, entry.path)
        except Exception as e:
            agent = ProjectAgent(name=entry.name.removesuffix(".md"), path=entry.path, error=str(e))
        agents.append(agent)
    if not any(a.default for a in agents):
        spec = default_spec or default_agent_spec(project)
        if spec is not None:
            agents.append(_project_agent(project, spec, None))
    return sorted(agents, key=lambda a: (not a.default, a.name, a.path or ""))


def _read_skills(project: Project) -> Iterator[tuple[Entry, SkillSpec | Exception]]:
    """The skill directories of the project, with their skill, or the error if it is invalid."""
    for entry in _list_optional_dir(project, SKILLS_DIR):
        if entry.type != "dir":
            continue
        path = f"{entry.path}/SKILL.md"
        try:
            # SKILL.md itself may be a symlink out of the project
            md_path = resolve_path(project, path)
            if not md_path.is_file():
                continue
            spec = SkillSpec.from_path(resolve_path(project, entry.path))
        except Exception as e:
            yield entry, e
        else:
            yield entry, spec


def get_skill(project: Project, name: str) -> SkillSpec | None:
    """A skill defined in the project, by its name or the name of its directory."""
    skills = [(e, s) for e, s in _read_skills(project) if isinstance(s, SkillSpec)]
    by_name = (s for _, s in skills if s.name == name)
    by_dir = (s for e, s in skills if e.name == name)
    return next(by_name, None) or next(by_dir, None)


def list_skills(project: Project) -> list[ProjectSkill]:
    """The skills defined in the project (`.geenii/skills/*/SKILL.md`), sorted by name; invalid ones have an `error`."""
    skills = []
    for entry, spec in _read_skills(project):
        path = f"{entry.path}/SKILL.md"
        if isinstance(spec, Exception):
            skill = ProjectSkill(name=entry.name, path=path, error=str(spec))
        else:
            skill = ProjectSkill(
                name=spec.name,
                path=path,
                description=spec.description,
                triggers=spec.triggers,
                allowed_tools=spec.allowed_tools or [],
            )
        skills.append(skill)
    return sorted(skills, key=lambda s: (s.name, s.path))


def _read_mcp_config(project: Project) -> dict:
    """The project's mcp.json, with an object for `mcpServers`."""
    data, _ = read_file(project, MCP_CONFIG_PATH)
    content = json.loads(data)
    # JSON escapes may hold lone surrogates, which can't be encoded in a response
    json.dumps(content, ensure_ascii=False).encode("utf-8")
    if not isinstance(content, dict):
        raise ValueError("expected a JSON object")  # noqa: TRY004 - invalid file content, not a wrong argument type
    servers = content.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("'mcpServers' must be an object")  # noqa: TRY004
    return {**content, "mcpServers": servers}


def mcp_server_configs(project: Project) -> dict[str, dict]:
    """The valid MCP servers defined in the project, by name, ready for a client: with `${VAR}` expanded (the `env`
    of the user's mcp.json and of the project's, which wins), and the project directory as working directory."""
    try:
        content = _read_mcp_config(project)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.warning(f"Could not read '{MCP_CONFIG_PATH}' of project '{project.path}': {e}")
        return {}
    env = {}
    try:
        env.update(read_root_mcp_config().get("env") or {})
    except Exception as e:
        logger.warning(f"Could not read the user's MCP config: {e}")
    if isinstance(content.get("env"), dict):
        env.update(content["env"])

    configs = {}
    for name, conf in content["mcpServers"].items():
        if not _MCP_SERVER_NAME_PATTERN.fullmatch(name) or _mcp_server(name, conf).error is not None:
            logger.warning(f"Skipping invalid MCP server '{name}' of project '{project.path}'")
            continue
        expanded = expand_server_config(conf, env)
        if expanded.get("command"):
            cwd = expanded.get("cwd")
            expanded["cwd"] = os.path.normpath(os.path.join(project.path, cwd if isinstance(cwd, str) else ""))
            # otherwise, the process would keep running after the client is closed
            expanded.setdefault("keep_alive", False)
        configs[name] = expanded
    return configs


def _mcp_server(name: str, conf: object) -> ProjectMcpServer:
    try:
        entry = _McpServerEntry.model_validate(conf)
    except pydantic.ValidationError as e:
        # not str(e), which contains the values (e.g. secrets)
        errors = e.errors(include_input=False, include_context=False, include_url=False)
        error = "; ".join(": ".join(filter(None, [".".join(map(str, x["loc"])), x["msg"]])) for x in errors)
        return ProjectMcpServer(name=name, path=MCP_CONFIG_PATH, error=error)
    return ProjectMcpServer(
        name=name,
        path=MCP_CONFIG_PATH,
        type=get_mcp_server_type(entry.model_dump()),
        url=entry.url,
        command=entry.command,
        args=entry.args or [],
        env=dict.fromkeys(entry.env or {}, MASKED_VALUE),
        headers=dict.fromkeys(entry.headers or {}, MASKED_VALUE),
    )


def list_mcp_servers(project: Project) -> list[ProjectMcpServer]:
    """The MCP servers defined in the project (`.geenii/mcp.json`), sorted by name; invalid ones have an `error`.
    Values are as in the file (`${VAR}` is not expanded), with `env` and `headers` masked. Servers are not contacted."""
    try:
        servers = _read_mcp_config(project)["mcpServers"]
    except FileNotFoundError:
        return []
    except Exception as e:
        logger.warning(f"Could not read '{MCP_CONFIG_PATH}' of project '{project.path}': {e}")
        return [ProjectMcpServer(name=config.MCP_CONFIG_FILE, path=MCP_CONFIG_PATH, error=str(e))]
    return [_mcp_server(name, servers[name]) for name in sorted(servers)]
