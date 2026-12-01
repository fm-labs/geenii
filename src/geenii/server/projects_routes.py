import base64
import binascii
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal

import pydantic
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import Response

from geenii import config, project_integrations, project_mcp, projects
from geenii.agent.registry import AgentSpec
from geenii.datamodels import Problem
from geenii.g import init_global_agent_registry
from geenii.projects import Project
from geenii.utils.git_util import GitInfo, get_git_info

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["projects"])

Encoding = Literal["utf-8", "base64"]


class ProjectInfo(BaseModel):
    id: str
    name: str
    path: str
    trusted: bool
    readonly: bool
    exists: bool


class ProjectDetails(ProjectInfo):
    """A single project. Metadata that is too expensive for the project list belongs here, as one
    optional field per topic, filled in by _project_details()."""

    # None if the project isn't trusted or doesn't exist
    default_agent: str | None = None  # name of the built-in agent of the project, see GET /agents/{name}
    agents: list[projects.ProjectAgent] | None = None
    skills: list[projects.ProjectSkill] | None = None
    mcp_servers: list[projects.ProjectMcpServer] | None = None
    integrations: list[project_integrations.ProjectIntegration] | None = None
    git: GitInfo | None = None  # also None if the project directory isn't the root of a git repository or worktree


class ProjectSettings(BaseModel):
    trusted: bool
    readonly: bool


class AddProjectInput(BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    path: str = pydantic.Field(..., min_length=1, description="Absolute path of an existing directory")
    trusted: pydantic.StrictBool = False
    readonly: pydantic.StrictBool = False


class ProjectSettingsInput(BaseModel):
    """Settings that are left out are not changed."""

    model_config = pydantic.ConfigDict(extra="forbid")

    trusted: pydantic.StrictBool = False
    readonly: pydantic.StrictBool = False


class ProjectEntry(BaseModel):
    model_config = pydantic.ConfigDict(from_attributes=True)

    name: str
    path: str  # relative to the project directory
    type: projects.EntryType  # symlinks have the type of their target, "other" if they lead out of the project
    symlink: bool
    size: int | None  # files only
    modified: float  # unix timestamp


class ProjectDir(BaseModel):
    path: str  # relative to the project directory, "" for the project directory itself
    entries: list[ProjectEntry]


class ProjectFileInfo(BaseModel):
    path: str  # relative to the project directory
    size: int
    modified: float  # unix timestamp


class ProjectFile(ProjectFileInfo):
    encoding: Encoding  # base64 for files that aren't valid UTF-8
    content: str


class WriteFileInput(BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    content: str
    encoding: Encoding = "utf-8"
    create_dirs: bool = pydantic.Field(False, description="Create missing parent directories")


FilePath = Annotated[str, Query(min_length=1, description="File path relative to the project directory")]

FILE_RESPONSES: dict = {
    400: {"model": Problem, "description": "Invalid path"},
    403: {"model": Problem, "description": "Project not trusted, path outside of the project, or permission denied"},
    404: {"model": Problem, "description": "Project or path not found"},
}


def _project_info(project: Project) -> ProjectInfo:
    return ProjectInfo(
        id=project.id,
        name=project.name,
        path=project.path,
        trusted=project.trusted,
        readonly=project.readonly,
        exists=project.exists,
    )


def _replaced_default_agent(request: Request, project: Project) -> AgentSpec | None:
    """The spec of the agent file outside of the project that replaces its default agent, if there is one."""
    agent_registry = getattr(request.app.state, "agent_registry", None)
    spec = agent_registry.get_config(project.default_agent) if agent_registry is not None else None
    if spec is None or spec.file_path is None or Path(spec.file_path).resolve().is_relative_to(project.path):
        return None
    return spec


def _project_details(request: Request, project: Project) -> ProjectDetails:
    # Metadata read from the project directory must consider that the project may be untrusted, or not exist
    details = ProjectDetails(**_project_info(project).model_dump())
    if project.trusted and project.exists:
        details.default_agent = project.default_agent
        details.agents = projects.list_agents(project, _replaced_default_agent(request, project))
        details.skills = projects.list_skills(project)
        details.mcp_servers = projects.list_mcp_servers(project)
        details.integrations = project_integrations.list_integrations(project)
        details.git = get_git_info(project.path)
    return details


def dep_project(project_id: str) -> Project:
    project = projects.get_project(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found.")
    return project


def dep_trusted_project(project: Annotated[Project, Depends(dep_project)]) -> Project:
    """File access needs a project marked as trusted in the user settings."""
    if not project.trusted:
        raise HTTPException(status_code=403, detail=f"Project '{project.path}' is not trusted.")
    if not project.exists:
        raise HTTPException(status_code=404, detail=f"Project directory '{project.path}' does not exist.")
    return project


TrustedProject = Annotated[Project, Depends(dep_trusted_project)]


def _reload_agents(request: Request) -> None:
    """To be called when the trusted projects changed (agents are only loaded from those), or whether one of them
    is readonly (its default agent has other tools then)."""
    project_mcp.close_untrusted_clients()
    agent_registry = getattr(request.app.state, "agent_registry", None)
    if agent_registry is not None:
        init_global_agent_registry(agent_registry, projects=True)


@contextmanager
def _settings_errors(project_id: str) -> Iterator[None]:
    try:
        yield
    except KeyError:  # removed in the meantime
        raise HTTPException(status_code=404, detail=f"Project '{project_id}' not found.")
    except ValueError as e:
        raise HTTPException(status_code=500, detail=f"Can't update the user settings: {e}")


@contextmanager
def _http_errors(path: str) -> Iterator[None]:
    try:
        yield
    except projects.PathNotAllowedError as e:
        logger.warning(f"Rejected project file access: {e}")
        raise HTTPException(status_code=403, detail=str(e))
    except projects.ReadonlyError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except projects.FileTooLargeError as e:
        raise HTTPException(status_code=413, detail=str(e))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"'{path}' not found.")
    except PermissionError:
        raise HTTPException(status_code=403, detail=f"Permission denied: '{path}'.")
    except (NotADirectoryError, FileExistsError):
        raise HTTPException(status_code=400, detail=f"'{path}' is not a directory, or is inside of a file.")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except OSError as e:
        logger.error(f"Project file access failed for '{path}': {e}")
        raise HTTPException(status_code=500, detail=f"Could not access '{path}': {e.strerror or e}")


@router.get("/")
def list_projects() -> list[ProjectInfo]:
    """The projects configured in the user settings, with their resolved paths."""
    return [_project_info(p) for p in projects.list_projects()]


@router.post(
    "/",
    status_code=201,
    responses={
        400: {"model": Problem, "description": "Not an absolute path of an existing directory"},
        403: {"model": Problem, "description": "Not within the allowed project roots"},
        409: {"model": Problem, "description": "Already a project"},
    },
)
def add_project(body: AddProjectInput, request: Request) -> ProjectInfo:
    """
    Register an existing directory as a project in the user settings. Its path is saved resolved (symlinks).
    It must be within the `allowed_project_roots` of the user settings.
    """
    if not os.path.isabs(body.path) or "\0" in body.path:
        raise HTTPException(status_code=400, detail="The path must be an absolute path.")
    path = os.path.realpath(body.path)
    project = Project(path=path, trusted=body.trusted, readonly=body.readonly)
    with _settings_errors(project.id):
        try:
            config.add_project(path, {"trusted": body.trusted, "readonly": body.readonly})
        except config.ProjectRootError:
            logger.warning(f"Rejected project outside of the allowed project roots: '{path}'")
            raise HTTPException(
                status_code=403,
                detail=f"'{body.path}' is not within the allowed project roots ('allowed_project_roots' setting).",
            )
        except NotADirectoryError:
            raise HTTPException(status_code=400, detail=f"'{body.path}' is not a directory.")
        except config.ProjectExistsError:
            raise HTTPException(status_code=409, detail=f"'{path}' is already a project.")
    logger.info(f"Project '{path}' added (trusted={body.trusted}, readonly={body.readonly})")
    if project.trusted:
        _reload_agents(request)
    return _project_info(project)


@router.delete(
    "/{project_id}", status_code=204, responses={404: {"model": Problem, "description": "Project not found"}}
)
def remove_project(project: Annotated[Project, Depends(dep_project)], request: Request) -> None:
    """
    Remove a project from the user settings. The project directory is not touched.
    """
    with _settings_errors(project.id):
        config.remove_project(project.path)
    logger.info(f"Project '{project.path}' removed")
    if project.trusted:
        _reload_agents(request)


@router.get("/{project_id}", responses={404: {"model": Problem, "description": "Project not found"}})
def get_project(request: Request, project: Annotated[Project, Depends(dep_project)]) -> ProjectDetails:
    """The details of one project. For untrusted projects, or if the directory doesn't exist, metadata from the
    project directory is null."""
    return _project_details(request, project)


@router.get("/{project_id}/settings", responses={404: {"model": Problem, "description": "Project not found"}})
def get_project_settings(project: Annotated[Project, Depends(dep_project)]) -> ProjectSettings:
    """The settings of a project."""
    return ProjectSettings(trusted=project.trusted, readonly=project.readonly)


@router.patch("/{project_id}/settings", responses={404: {"model": Problem, "description": "Project not found"}})
def update_project_settings(
    project: Annotated[Project, Depends(dep_project)], body: ProjectSettingsInput, request: Request
) -> ProjectSettings:
    """
    Change the given settings of a project in the user settings, and return all of its settings.
    """
    values = body.model_dump(exclude_unset=True)
    if values:
        with _settings_errors(project.id):
            config.update_project_settings(project.path, values)
        logger.info(f"Settings of project '{project.path}' changed: {values}")
    settings = ProjectSettings(
        trusted=values.get("trusted", project.trusted), readonly=values.get("readonly", project.readonly)
    )
    if settings.trusted != project.trusted or (settings.trusted and settings.readonly != project.readonly):
        _reload_agents(request)
    return settings


@router.get("/{project_id}/dir", responses=FILE_RESPONSES)
def list_project_dir(
    project: TrustedProject,
    path: Annotated[str, Query(description="Directory path relative to the project directory")] = "",
) -> ProjectDir:
    """
    The contents of a directory in the project (not recursive, including hidden files).
    """
    with _http_errors(path):
        target = projects.resolve_path(project, path)
        entries = projects.list_dir(project, path)
        return ProjectDir(
            path=projects.relative_path(project, target),
            entries=[ProjectEntry.model_validate(e) for e in entries],
        )


@router.get(
    "/{project_id}/file",
    responses={**FILE_RESPONSES, 413: {"model": Problem, "description": "File too large"}},
)
def read_project_file(project: TrustedProject, path: FilePath) -> ProjectFile:
    """
    The contents of a file in the project: as text, or base64 encoded if it isn't valid UTF-8.
    """
    with _http_errors(path):
        target = projects.resolve_path(project, path)
        data, st = projects.read_file(project, path)
    encoding: Encoding = "utf-8"
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        encoding, content = "base64", base64.b64encode(data).decode("ascii")
    return ProjectFile(
        path=projects.relative_path(project, target),
        size=len(data),
        modified=st.st_mtime,
        encoding=encoding,
        content=content,
    )


@router.put(
    "/{project_id}/file",
    responses={
        **FILE_RESPONSES,
        403: {"model": Problem, "description": FILE_RESPONSES[403]["description"] + ", or project readonly"},
        201: {"model": ProjectFileInfo, "description": "File created"},
        413: {"model": Problem, "description": "Content too large"},
    },
)
def write_project_file(
    project: TrustedProject, path: FilePath, body: WriteFileInput, response: Response
) -> ProjectFileInfo:
    """
    Create (201) or replace (200) a file in the project. 403 if the project is readonly.
    """
    if body.encoding == "base64":
        try:
            data = base64.b64decode(body.content, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=400, detail="The content is not valid base64.")
    else:
        data = body.content.encode("utf-8")
    with _http_errors(path):
        target = projects.resolve_path(project, path)
        st, created = projects.write_file(project, path, data, create_dirs=body.create_dirs)
    logger.info(f"Project file written: '{target}' ({len(data)} bytes)")
    if created:
        response.status_code = 201
    return ProjectFileInfo(path=projects.relative_path(project, target), size=st.st_size, modified=st.st_mtime)
