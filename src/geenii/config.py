from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Callable
from os.path import realpath
from pathlib import Path
from typing import Any

import dotenv

from geenii.utils.os_util import get_user_home_dir


def _envvar(var: str, default: str | None = None) -> str: # | None:
    return os.environ.get(var, default)


APP_VERSION = "0.4.3"

GEENII_USER_HOME = get_user_home_dir()
GEENII_WORKING_DIR = realpath(_envvar("GEENII_WORKING_DIR", os.getcwd()))

GEENII_CHAT_SESSIONS_DIR = Path(GEENII_USER_HOME) / ".geenii" / "chats"

# Load environment variables from the project and user .env files, if they exist.
# Without override the first source to set a variable wins: shell > project .env > user .env
dotenv.load_dotenv(os.path.join(GEENII_WORKING_DIR, ".geenii", ".env.local"), override=False, verbose=True)
dotenv.load_dotenv(os.path.join(GEENII_WORKING_DIR, ".geenii", ".env"), override=False, verbose=True)
dotenv.load_dotenv(os.path.join(GEENII_USER_HOME, ".geenii", ".env"), override=False, verbose=True)

GEENII_CACHE_DIR = _envvar("GEENII_CACHE_DIR", os.path.join(GEENII_USER_HOME, ".cache", "geenii"))
GEENII_CACHE_DISABLED = _envvar("GEENII_CACHE_DISABLED", "false").lower() == "true"

GEENII_APPS_INSTALL_DIR = _envvar("GEENII_APPS_INSTALL_DIR", os.path.join(GEENII_USER_HOME, ".geenii", "apps"))

# Default minimum age (seconds since a process finished) before the process manager's gc removes it
PM_GC_MAX_AGE = float(_envvar("GEENII_PM_GC_MAX_AGE", str(7 * 24 * 3600)))

# GEENII_BIN = os.getenv("GEENII_BIN", "geenii")

# Static web GUI served by the API server (defaults to the repo's www/ folder)
WWW_DIR = _envvar(
    "GEENII_WWW_DIR",
    None,  # os.path.join(os.path.dirname(__file__), os.pardir, os.pardir, "www"),
)

GEENII_MEMORY_ENGINE = "file"

FERNET_SECRET_KEY = _envvar("FERNET_SECRET_KEY", "")

MCP_CONFIG_FILE = "mcp.json"
MCP_INIT_TIMEOUT = float(_envvar("GEENII_MCP_INIT_TIMEOUT", "30"))
# The API server discovers the tools of all configured MCP servers in the background at startup
MCP_AUTOLOAD = _envvar("GEENII_MCP_AUTOLOAD", "true").lower() == "true"
# Number of MCP servers whose tools are discovered at the same time
MCP_LOAD_CONCURRENCY = int(_envvar("GEENII_MCP_LOAD_CONCURRENCY", "4"))
# How long an agent waits for an MCP server that is still loading, before it starts without that server's tools
MCP_AGENT_WAIT_TIMEOUT = float(_envvar("GEENII_MCP_AGENT_WAIT_TIMEOUT", "90"))
# Seconds before a server whose discovery failed is tried again on the next request for its tools
MCP_RETRY_COOLDOWN = float(_envvar("GEENII_MCP_RETRY_COOLDOWN", "60"))

# Completion models
# DEFAULT_COMPLETION_MODEL= "openai:gpt-4o-mini"
DEFAULT_COMPLETION_MODEL = _envvar("GEENII_DEFAULT_COMPLETION_MODEL", "ollama:gemma4:latest")

# Image generation
# DEFAULT_IMAGE_GENERATION_MODEL="stable-diffusion:stable-diffusion:latest" # need GPU
DEFAULT_IMAGE_GENERATION_MODEL = _envvar("GEENII_DEFAULT_IMAGE_GENERATION_MODEL", "openai:dall-e-2")
# Audio generation / Text-to-Speech
DEFAULT_AUDIO_GENERATION_MODEL = _envvar("GEENII_DEFAULT_AUDIO_GENERATION_MODEL", "hf:llama-2:latest")
# Audio transcription / Speech-to-Text
# DEFAULT_AUDIO_TRANSCRIPTION_MODEL="whisper:whisper-1:latest"
DEFAULT_AUDIO_TRANSCRIPTION_MODEL = _envvar("GEENII_DEFAULT_AUDIO_TRANSCRIPTION_MODEL", "openai:whisper-1")
DEFAULT_AUDIO_TRANSLATION_MODEL = _envvar("GEENII_DEFAULT_AUDIO_TRANSLATION_MODEL", "whisper:whisper-1:latest")

# Vendor specific
WHISPERCPP_IMAGE = "whispercpp:latest"

OPENAI_API_KEY = _envvar("OPENAI_API_KEY", "")
OPENAI_CHATGPT_DEFAULT_MODEL = _envvar("OPENAI_CHATGPT_DEFAULT_MODEL", "gpt-4o-mini")

ANTHROPIC_API_KEY = _envvar("ANTHROPIC_API_KEY", "")
ANTHROPIC_BASE_URL = _envvar("ANTHROPIC_BASE_URL", None)

OLLAMA_HOST = _envvar("OLLAMA_HOST", "http://localhost:11434")  # default Ollama API endpoint
OLLAMA_API_KEY = _envvar("OLLAMA_API_KEY", "")

# Database settings
MONGODB_URI = _envvar("MONGODB_URI", "")
MONGODB_DB_NAME = _envvar("MONGODB_DB_NAME", "geenii_brain0")

# Redis settings
REDIS_URI = _envvar("REDIS_URI", "")

# ### Chat settings ###
# # Path to the SQLite database file for storing chat history and related data
# CHAT_DB_PATH = _envvar("GEENII_CHAT_DB_PATH", f"{CACHE_DIR}/chat.db")
#
# # A unique namespace UUID for generating deterministic UUIDs for DM room IDs.
# CHAT_DM_NAMESPACE =  _envvar("GEENII_CHAT_DM_NAMESPACE", "a7f3c2e1-4b8d-5a9f-8c3e-2d1b6f0e4a7c")
# CHAT_GROUP_NAMESPACE =  _envvar("GEENII_CHAT_GROUP_NAMESPACE", "b7f3c2e1-8b4d-5a9f-8c3e-2d1b6f0e4a7a")


# def get_user_dir():
#     if not os.path.exists(GEENII_DIR):
#         os.makedirs(GEENII_DIR, exist_ok=True)
#     return GEENII_DIR
#
#
# def get_data_dir():
#     #home_dir = get_user_home_dir()
#     #user_dir = os.path.join(home_dir, ".geenii")
#     #if not os.path.exists(user_dir):
#     #    os.makedirs(user_dir, exist_ok=True)
#     #return user_dir
#     if not os.path.exists(GEENII_DATA_DIR):
#         os.makedirs(GEENII_DATA_DIR, exist_ok=True)
#     return GEENII_DATA_DIR


# Default `cors` section of settings.json, passed to the server's CORSMiddleware.
# Origins are full origins (scheme://host[:port]), "*" allows any origin.
DEFAULT_CORS_SETTINGS: dict = {
    "allow_origins": [
        "http://localhost:33311",  # web UI and Firefox sidebar served by the server itself
        "tauri://localhost",  # desktop app on macOS and Linux
        "http://tauri.localhost",  # desktop app on Windows
        "http://localhost:1430",  # desktop app dev server (vite, see geenii-ui/src-tauri/tauri.conf.json)
    ],
    # desktop app sites served by its geenii: scheme (geenii://localhost/<siteId>/..., see geenii-ui/src-tauri/src/lib.rs);
    # on Windows custom schemes are served as http://<scheme>.localhost;
    # plus http://localhost on any port (local dev servers and other local browser clients)
    "allow_origin_regex": r"^(geenii://[A-Za-z0-9.-]+|http://geenii\.localhost|http://localhost(:[0-9]+)?)$",
    "allow_methods": ["*"],
    "allow_headers": ["*"],
    "allow_credentials": False,
}


def read_user_settings() -> dict:
    settings_path = user_settings_path()
    default_settings = {
        "theme": "system",  # options: "light", "dark", "system"
        "notifications": True,
        "language": "en-US",
        "environment": {},
        "skill_dirs": [],
        "projects": {},  # "/path/to/project/dir": {"trusted": true}
        "allowed_project_roots": [],  # ["/path/to/projects",]
        "plugin_dirs": [],  # ["/path/to/plugin/module/",]
        "cors": dict(DEFAULT_CORS_SETTINGS),
    }
    if os.path.exists(settings_path):
        try:
            with open(settings_path, "r") as f:
                settings = json.load(f)
                return settings
        except Exception as e:
            print(f"Error reading user settings: {e}")
            return default_settings
    else:
        return default_settings


def write_user_settings(settings: dict):
    print(f"Saving settings: {settings}")
    try:
        with open(user_settings_path(), "w") as f:
            json.dump(settings, f, indent=4)
    except Exception as e:
        print(f"Error writing user settings: {e}")


def user_settings_path() -> str:
    return os.path.join(GEENII_USER_HOME, ".geenii", "settings.json")


# Serializes read-modify-write of the user settings within this process
_settings_lock = threading.Lock()


def update_user_settings(update: Callable[[dict], None]) -> dict:
    """Apply UPDATE to the user settings file and write it back; returns the new settings.

    Unlike write_user_settings(), this raises on errors instead of losing them: a
    malformed file is not overwritten (ValueError), and write errors propagate. A
    missing file starts out empty, so defaults aren't written into it. Written atomically.
    """
    path = user_settings_path()
    with _settings_lock:
        settings: dict = {}
        if os.path.isfile(path):
            with open(path) as f:
                settings = json.load(f)
            if not isinstance(settings, dict):
                raise ValueError(f"{path} is not a JSON object")
        update(settings)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".json", dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(settings, f, indent=4)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise
    return settings


PROVIDER_PACKAGE_PREFIX = "geenii-provider-"


def get_provider_config(name: str) -> dict | None:
    """The config of the provider NAME from the `providers` section of the user settings
    (set up in the UI, see settings_routes), or None if it isn't set up or is disabled.

    NAME is the provider key (e.g. "ollama"); a package name ("geenii-provider-ollama") works too.
    """
    # TODO: read secrets (api keys, ...) from the secure config storage
    key = name.removeprefix(PROVIDER_PACKAGE_PREFIX)
    providers = read_user_settings().get("providers")
    entry = providers.get(key) if isinstance(providers, dict) else None
    if not isinstance(entry, dict) or entry.get("enabled", True) is not True:
        return None
    conf = entry.get("config")
    return dict(conf) if isinstance(conf, dict) else {}


def _normalize_dir(path: str) -> str:
    return realpath(os.path.expanduser(path))


def get_projects() -> dict[str, dict]:
    """The `projects` section of the user settings, keyed by the resolved project directory.
    Project directories must be absolute paths; others are skipped."""
    projects = read_user_settings().get("projects") or {}
    result = {}
    for d, conf in projects.items():
        if not os.path.isabs(d):
            print(f"Warning: Project directory '{d}' is not an absolute path, ignoring it.")
            continue
        result[realpath(d)] = conf or {}
    return result


def geenii_home() -> Path:
    """geenii's data folder: GEENII_HOME if set, else ~/.geenii."""
    home = Path(os.environ.get("GEENII_HOME") or Path(GEENII_USER_HOME or Path.home()) / ".geenii").expanduser()
    home.mkdir(parents=True, exist_ok=True)
    return home


def project_paths(trusted_only: bool = False) -> list[str]:
    """The configured project directories (resolved, absolute)."""
    return [d for d, conf in get_projects().items() if not trusted_only or conf.get("trusted") is True]


def get_project_dir(path: str) -> str | None:
    """The project directory that contains the path (or is the path itself), or None.
    With nested projects the innermost one wins."""
    target = Path(_normalize_dir(path))
    matches = [d for d in get_projects() if target.is_relative_to(d)]
    return max(matches, key=len, default=None)


def is_project_dir(path: str) -> bool:
    """Whether the directory is registered as a project in the user settings."""
    return _normalize_dir(path) in get_projects()


def is_project_dir_trusted(path: str) -> bool:
    """Whether the directory is a registered project marked as `"trusted": true`."""
    return get_projects().get(_normalize_dir(path), {}).get("trusted", False) is True


class ProjectExistsError(Exception):
    """The directory is already registered as a project."""


def _project_keys(projects: dict, path: str) -> list[str]:
    """The keys of a project (by its resolved directory) in the `projects` section of the user settings.
    The keys aren't resolved, so there may be several."""
    return [d for d in projects if os.path.isabs(d) and realpath(d) == path]


class ProjectRootError(Exception):
    """The directory is not within the allowed project roots."""


def _allowed_project_roots(settings: dict) -> list[str]:
    """The `allowed_project_roots` of the user settings, resolved. Entries that aren't absolute are skipped.
    Raises ValueError if it isn't a list of strings."""
    roots = settings.get("allowed_project_roots")
    if roots is None:
        return []
    if not isinstance(roots, list) or not all(isinstance(d, str) for d in roots):
        raise ValueError("'allowed_project_roots' is not a list of strings")
    result = []
    for d in roots:
        if not os.path.isabs(os.path.expanduser(d)):
            print(f"Warning: Allowed project root '{d}' is not an absolute path, ignoring it.")
            continue
        result.append(_normalize_dir(d))
    return result


def add_project(path: str, values: dict) -> None:
    """Register a directory (resolved) as a project in the user settings, with VALUES as its settings.

    Raises ProjectRootError if it isn't within (or one of) the `allowed_project_roots` of the user settings,
    NotADirectoryError if it isn't an existing directory, ProjectExistsError if it already is a project, and
    the errors of update_user_settings()."""

    def update(settings: dict) -> None:
        # First, so that nothing is revealed about other directories
        if not any(Path(path).is_relative_to(d) for d in _allowed_project_roots(settings)):
            raise ProjectRootError(path)
        if not os.path.isdir(path):
            raise NotADirectoryError(path)
        projects = settings.get("projects") or {}
        if not isinstance(projects, dict):
            raise ValueError("'projects' is not an object")  # noqa: TRY004 - invalid file content
        if _project_keys(projects, path):
            raise ProjectExistsError(path)
        settings["projects"] = {**projects, path: values}

    update_user_settings(update)


def remove_project(path: str) -> None:
    """Remove a project (by its resolved directory) from the user settings; its directory is not touched.
    Raises KeyError if it isn't registered, and the errors of update_user_settings()."""

    def update(settings: dict) -> None:
        projects = settings.get("projects") or {}
        keys = _project_keys(projects, path)
        if not keys:
            raise KeyError(path)
        for d in keys:
            del projects[d]

    update_user_settings(update)


def update_project_settings(path: str, values: dict) -> None:
    """Set VALUES in the user settings of a registered project (by its resolved directory), keeping its other
    settings. Raises KeyError if the project isn't registered, and the errors of update_user_settings()."""

    def update(settings: dict) -> None:
        projects = settings.get("projects") or {}
        keys = _project_keys(projects, path)
        if not keys:
            raise KeyError(path)
        for d in keys:
            projects[d] = {**(projects[d] or {}), **values}

    update_user_settings(update)


def is_project_conf_readonly(conf: dict) -> bool:
    """Whether a project's settings have `"readonly": true`. As it protects the project, any other value than
    false (or null) counts too."""
    return conf.get("readonly") not in (None, False)


def is_in_readonly_project(path: str) -> bool:
    """Whether the path is (in) a readonly project. With nested projects the innermost one decides."""
    target = Path(_normalize_dir(path))
    projects = get_projects()
    project = max((d for d in projects if target.is_relative_to(d)), key=len, default=None)
    return project is not None and is_project_conf_readonly(projects[project])


def makedirs_safe(path: str):
    try:
        os.makedirs(path, exist_ok=True)
    except Exception as e:
        print(f"Error creating directory {path}: {e}")


def make_app_directories():
    # ensure internal directories exist
    makedirs_safe(f"{GEENII_CACHE_DIR}")
    makedirs_safe(f"{GEENII_CACHE_DIR}/logs")


def agent_paths() -> list[tuple[str, str]]:
    return [
        (os.path.join(GEENII_WORKING_DIR, ".geenii", "agents"), "project"),
        (os.path.join(GEENII_USER_HOME, ".geenii", "agents"), "user"),
        ("/var/geenii/agents", "global"),
        ("/etc/geenii/agents", "global"),
    ]

def get_root_mcp_config_path() -> Path:
    """The user-level mcp.json; the base config that the working dir mcp.json overrides."""
    return Path(GEENII_USER_HOME) / ".geenii" / MCP_CONFIG_FILE


def get_mcp_config_paths() -> list[Path]:
    """All mcp.json files, in the order they are merged (later files win)."""
    return [
        get_root_mcp_config_path(),
        Path(GEENII_WORKING_DIR) / ".geenii" / MCP_CONFIG_FILE,
    ]


def skill_paths() -> list[str]:
    _skill_paths = [
        os.path.join(GEENII_WORKING_DIR, ".geenii", "skills"),
        os.path.join(GEENII_USER_HOME, ".geenii", "skills"),
    ]
    _settings = read_user_settings()
    for skill_dir in _settings.get("skill_dirs", []):
        if os.path.isdir(skill_dir):
            _skill_paths.append(skill_dir)
        else:
            print(f"Warning: Skill directory '{skill_dir}' does not exist or is not a directory.")

    # remove duplicates
    _skill_paths = list(dict.fromkeys(_skill_paths))
    return _skill_paths


def flow_dirs() -> list[str]:
    """Directories flows are loaded from: the user's, then the working directory's (without duplicates)"""
    dirs = [
        Path(GEENII_USER_HOME, ".geenii", "flows"),
        Path(GEENII_WORKING_DIR, ".geenii", "flows"),
    ]
    return list(dict.fromkeys(str(d.resolve()) for d in dirs))


def flow_service_dirs() -> list[str]:
    """Directories shared flow service definitions are loaded from: the user's, then the working
    directory's, which overrides the user's (without duplicates)"""
    dirs = [
        Path(GEENII_USER_HOME, ".geenii", "services"),
        Path(GEENII_WORKING_DIR, ".geenii", "services"),
    ]
    return list(dict.fromkeys(str(d.resolve()) for d in dirs))


def apps_dirs() -> list[str]:
    _apps_paths = [
        os.path.join(GEENII_USER_HOME, ".geenii", "apps"),
        os.path.join(GEENII_WORKING_DIR, ".geenii", "apps"),
        GEENII_APPS_INSTALL_DIR
    ]

    _settings = read_user_settings()
    for apps_dir in _settings.get("apps_dirs", []):
        if os.path.isdir(apps_dir):
            _apps_paths.append(apps_dir)
        else:
            print(f"Warning: apps directory '{apps_dir}' does not exist or is not a directory.")
    return _apps_paths


def project_skills_dir() -> str:
    """Where `geenii skills install` puts skills"""
    return os.path.join(GEENII_WORKING_DIR, ".geenii", "skills")


def get_cors_settings() -> dict[str, Any]:
    """The `cors` section of the user settings, merged over DEFAULT_CORS_SETTINGS.
    Invalid values are ignored (the default is used and a warning is printed)."""
    section = read_user_settings().get("cors")
    result = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULT_CORS_SETTINGS.items()}
    if section is None:
        return result
    if not isinstance(section, dict):
        print(f"Invalid 'cors' settings (expected an object), using defaults: {section!r}")
        return result
    for key in ("allow_origins", "allow_methods", "allow_headers"):
        if key in section:
            value = section[key]
            if isinstance(value, list) and all(isinstance(v, str) for v in value):
                result[key] = value
            else:
                print(f"Invalid 'cors.{key}' setting (expected a list of strings), using default: {value!r}")
    if "allow_origin_regex" in section:
        value = section["allow_origin_regex"]
        if value is None or isinstance(value, str):
            result["allow_origin_regex"] = value or None
        else:
            print(f"Invalid 'cors.allow_origin_regex' setting (expected a string), using default: {value!r}")
    if "allow_credentials" in section:
        value = section["allow_credentials"]
        if isinstance(value, bool):
            result["allow_credentials"] = value
        else:
            print(f"Invalid 'cors.allow_credentials' setting (expected a boolean), using default: {value!r}")
    return result
