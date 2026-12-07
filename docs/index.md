# Geenii Documentation

A minimal but powerful orchestration framework for agentic applications.

Geenii takes a **local-first, privacy-first** approach to AI workloads: a
unified API over local and remote LLM providers, agents defined as plain
markdown files, tool calling (including MCP servers), reusable skills, and a
scheduler for autonomous runs — all self-hosted, driven from the CLI.

## Quick orientation

```bash
geenii info                          # providers, models, environment
geenii agent "Hello, who are you?"   # run the default agent
geenii agents list                   # what agents are configured
geenii tools list                    # what tools are available
geenii skills list                   # what skills are installed
```

Agents, skills, and MCP servers are configured in the `.geenii/` directory of
your working directory — see [Configuration](user-guide/configuration.md) for
the layout.

## User Guide

How to set up, configure, and use Geenii.

- **[Installation](user-guide/installation.md)** — prerequisites, provider
  setup, and verification.
- **[Configuration](user-guide/configuration.md)** — the `.geenii/` directory,
  environment variables, `settings.json`, `mcp.json`, logs, and caches.
- **[Agents](user-guide/agents.md)** — defining agents in markdown, AgentSpec
  fields, running and listing agents.
- **[Scheduler](user-guide/scheduler.md)** — running agents on a cron schedule.
- **[Workers and Agent Mail](user-guide/workers.md)** — running agents
  unattended, sending them mail, and the shared blackboard.
- **[Docker](user-guide/docker.md)** — running Geenii in Docker.
- **[Cheatsheet](user-guide/cheatsheet.md)** — common commands at a glance.

## CLI Reference

Every command and option, one page per subcommand.

- **[CLI Reference Index](cli-reference/index.md)** — global options, full
  command tree, and links to each subcommand page.

## UI Guide

The geenii web UI (`geenii-ui`, a separate repository).

- **[Widgets in the UI](ui-guide/widgets.md)** — how the UI renders widgets,
  the desktop app's limits, adding your own widgets, and the demo commands.

## Developer Guide

For developers building on or extending Geenii: architecture, Python and
HTTP APIs, and extension points. To work on Geenii itself, see
[Contributing](https://github.com/fm-labs/geenii/blob/main/CONTRIBUTING.md).

- **[Architecture](developer-guide/architecture.md)** — components, package
  layout, request lifecycle, provider dispatch, state, and concurrency model.
- **[Agents](developer-guide/agents.md)** — agent runtime, agent registry and
  plugins, task queue, HITL controllers, and programmatic API.
- **[Workers](developer-guide/workers.md)** — the unattended serve loop,
  replies, tool approval policy, heartbeat, and delivery.
- **[Inter-Bot Communication](developer-guide/ibc.md)** — agent mail, the
  blackboard and the shared file store: storage, formats, atomicity, and the
  agent tools.
- **[Apps](developer-guide/apps.md)** — GeeApps: manifests, app types
  (including container and link apps), the daemon, and the HTTP API.
- **[Messages & Content Parts](developer-guide/messages.md)** —
  message formats, content part types, per-provider wire mappings, and the
  tool call flow.
- **[Providers & Models](developer-guide/providers.md)** — provider interfaces,
  implemented providers, request/response models, and how to add a provider.
- **[Tools](developer-guide/tools.md)** — tool types, built-ins, MCP server
  tools, and registering your own.
- **[MCP Servers](developer-guide/mcp.md)** — `mcp.json`, the MCP client and
  its connections, MCP tools, the `geenii mcp` CLI, and the `/mcp` HTTP API.
- **[Skills](developer-guide/skills.md)** — the `SKILL.md` format, discovery,
  selection, and how skill instructions reach the model.
- **[Sandbox](developer-guide/sandbox.md)** — Docker-based code isolation,
  security model, runtimes, and the Python API.
- **[Process Management](developer-guide/processes.md)** — the geenii
  daemon and its wire protocol; Supervisor, Scheduler and Process Manager
  APIs; the process event log.
- **[Flow](developer-guide/flow.md)** — step pipelines: flow specs, references
  between steps, built-in steps, and writing your own.
- **[Memory](developer-guide/memory.md)** — ChatMemory abstraction and
  persistence implementations.
- **[Usage Tracking](developer-guide/usage-tracking.md)** — how token usage
  is recorded per completion, the usage log format, the `/usage` command and
  usage statistics.
- **[Logging](developer-guide/logging.md)** — what gets logged where:
  Python logging setup, JSONL log formats, process and service output.
- **[HTTP Server](developer-guide/server.md)** — the FastAPI `/api/v1` API:
  endpoints, error format, streamed agent chats, security.
- **[Widgets](developer-guide/widgets.md)** — the `widget` content part:
  sending widgets, built-in widgets and their data, security, custom widgets.
- **[Building](developer-guide/building.md)** — build targets (wheel,
  PyInstaller binaries, Docker image) and entry points.
