"""
Integrations of a project: other tools (AI assistants, editors, programming environments, ...) that have files or
folders in its directory.

Detected by the names of the entries in the project directory only; nothing is read, and subdirectories are not searched.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from geenii import projects
from geenii.projects import Entry, PathNotAllowedError, Project

logger = logging.getLogger(__name__)

IntegrationKind = Literal["ai", "editor", "lang", "dev"]


@dataclass(frozen=True)
class IntegrationEntry:
    """A file or folder of an integration."""

    path: str  # relative to the project directory
    type: Literal["dir", "file"]


@dataclass(frozen=True)
class ProjectIntegration:
    """A tool that has files or folders in the project."""

    id: str
    name: str
    kind: IntegrationKind
    entries: list[IntegrationEntry]  # those it was detected by


@dataclass(frozen=True)
class _Known:
    id: str
    name: str
    kind: IntegrationKind
    # Names in the project directory. With a "/" at the end: directories, otherwise files. "*" at the start: any name.
    markers: tuple[str, ...]


# in the order they are listed
KNOWN_INTEGRATIONS = (
    _Known("agent-instructions", "Agent instructions", "ai", ("AGENTS.md", ".agents/")),
    _Known("claude-code", "Claude Code", "ai", (".claude/", "CLAUDE.md", "CLAUDE.local.md", ".mcp.json")),
    _Known("codex", "Codex", "ai", (".codex/",)),
    _Known("gemini-cli", "Gemini CLI", "ai", (".gemini/", "GEMINI.md")),
    _Known("cursor", "Cursor", "ai", (".cursor/", ".cursorrules", ".cursorignore")),
    _Known("windsurf", "Windsurf", "ai", (".windsurf/", ".windsurfrules")),
    _Known("cline", "Cline", "ai", (".clinerules/", ".clinerules")),
    _Known("roo-code", "Roo Code", "ai", (".roo/", ".roorules", ".roomodes")),
    _Known("continue", "Continue", "ai", (".continue/",)),
    _Known("aider", "Aider", "ai", (".aider.conf.yml", ".aiderignore")),
    _Known("opencode", "OpenCode", "ai", (".opencode/", "opencode.json", "opencode.jsonc")),
    _Known("kiro", "Kiro", "ai", (".kiro/",)),
    _Known("junie", "Junie", "ai", (".junie/",)),
    _Known("amazon-q", "Amazon Q", "ai", (".amazonq/",)),
    _Known("vscode", "VS Code", "editor", (".vscode/", "*.code-workspace")),
    _Known("jetbrains", "JetBrains IDE", "editor", (".idea/", "*.iml")),
    _Known("visual-studio", "Visual Studio", "editor", (".vs/", "*.sln", "*.slnx")),
    _Known("xcode", "Xcode", "editor", ("*.xcodeproj/", "*.xcworkspace/")),
    _Known("zed", "Zed", "editor", (".zed/",)),
    _Known("sublime-text", "Sublime Text", "editor", ("*.sublime-project",)),
    _Known("editorconfig", "EditorConfig", "editor", (".editorconfig",)),
    # programming environments: by their manifests and config, not by installed packages or build output
    _Known(
        "node",
        "Node.js",
        "lang",
        (
            "package.json",
            "package-lock.json",
            "npm-shrinkwrap.json",
            "yarn.lock",
            "pnpm-lock.yaml",
            "pnpm-workspace.yaml",
            ".npmrc",
            ".nvmrc",
            ".node-version",
        ),
    ),
    _Known("typescript", "TypeScript", "lang", ("tsconfig.json", "tsconfig.base.json")),
    _Known("bun", "Bun", "lang", ("bun.lock", "bun.lockb", "bunfig.toml")),
    _Known("deno", "Deno", "lang", ("deno.json", "deno.jsonc", "deno.lock")),
    _Known(
        "python",
        "Python",
        "lang",
        (
            "pyproject.toml",
            "setup.py",
            "setup.cfg",
            "requirements.txt",
            "requirements-dev.txt",
            "Pipfile",
            "Pipfile.lock",
            "poetry.lock",
            "uv.lock",
            "pdm.lock",
            "pixi.toml",
            "environment.yml",
            "environment.yaml",
            "tox.ini",
            ".python-version",
        ),
    ),
    _Known("go", "Go", "lang", ("go.mod", "go.sum", "go.work")),
    _Known("rust", "Rust", "lang", ("Cargo.toml", "Cargo.lock", "rust-toolchain", "rust-toolchain.toml")),
    _Known(
        "php",
        "PHP",
        "lang",
        ("composer.json", "composer.lock", "artisan", "phpunit.xml", "phpunit.xml.dist", ".php-version"),
    ),
    _Known("ruby", "Ruby", "lang", ("Gemfile", "Gemfile.lock", "Rakefile", "*.gemspec", ".ruby-version")),
    _Known(
        "java",
        "Java/JVM",
        "lang",
        (
            "pom.xml",
            "mvnw",
            "build.gradle",
            "build.gradle.kts",
            "settings.gradle",
            "settings.gradle.kts",
            "gradlew",
            ".java-version",
            ".sdkmanrc",
        ),
    ),
    _Known("scala", "Scala", "lang", ("build.sbt", "build.sc", "build.mill")),
    _Known("clojure", "Clojure", "lang", ("deps.edn", "project.clj", "shadow-cljs.edn")),
    # not *.sln, which can also be C++ only
    _Known("dotnet", ".NET", "lang", ("*.csproj", "*.fsproj", "*.vbproj", "global.json", "Directory.Build.props")),
    _Known(
        "c-cpp",
        "C/C++",
        "lang",
        ("CMakeLists.txt", "CMakePresets.json", "meson.build", "conanfile.txt", "conanfile.py", "vcpkg.json"),
    ),
    _Known("swift", "Swift", "lang", ("Package.swift", "Package.resolved", ".swift-version")),
    _Known("dart", "Dart/Flutter", "lang", ("pubspec.yaml", "pubspec.lock")),
    _Known("elixir", "Elixir", "lang", ("mix.exs", "mix.lock")),
    _Known("erlang", "Erlang", "lang", ("rebar.config", "rebar.lock")),
    _Known("haskell", "Haskell", "lang", ("stack.yaml", "cabal.project", "*.cabal")),
    _Known("ocaml", "OCaml", "lang", ("dune-project", "*.opam")),
    _Known("zig", "Zig", "lang", ("build.zig", "build.zig.zon")),
    _Known("julia", "Julia", "lang", ("Project.toml", "JuliaProject.toml")),
    _Known("r", "R", "lang", ("renv.lock", "*.Rproj")),
    _Known("perl", "Perl", "lang", ("cpanfile", "Makefile.PL", "Build.PL")),
    _Known("lua", "Lua", "lang", ("*.rockspec", ".luarc.json", ".luacheckrc")),
    _Known("nix", "Nix", "lang", ("flake.nix", "shell.nix", "default.nix")),
    _Known("mise-asdf", "mise/asdf", "lang", ("mise.toml", ".mise.toml", ".tool-versions")),
    _Known("github", "GitHub", "dev", (".github/",)),
    _Known("gitlab", "GitLab", "dev", (".gitlab/", ".gitlab-ci.yml")),
    _Known("devcontainer", "Dev Container", "dev", (".devcontainer/", ".devcontainer.json")),
    _Known(
        "docker",
        "Docker",
        "dev",
        ("Dockerfile", "compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml"),
    ),
)


def _matches(marker: str, entry: Entry) -> bool:
    is_dir = marker.endswith("/")
    if entry.type != ("dir" if is_dir else "file"):
        return False
    name = marker.removesuffix("/")
    return entry.name.endswith(name[1:]) if name.startswith("*") else entry.name == name


def list_integrations(project: Project) -> list[ProjectIntegration]:
    """The known integrations found in the project directory. Symlinks count if they don't lead out of the project."""
    try:
        entries = projects.list_dir(project)
    except (OSError, PathNotAllowedError) as e:
        logger.warning(f"Could not detect the integrations of project '{project.path}': {e}")
        return []
    integrations = []
    for known in KNOWN_INTEGRATIONS:
        found = [
            IntegrationEntry(path=e.path, type="dir" if e.type == "dir" else "file")
            for e in entries
            if any(_matches(m, e) for m in known.markers)
        ]
        if found:
            integrations.append(ProjectIntegration(id=known.id, name=known.name, kind=known.kind, entries=found))
    return integrations
