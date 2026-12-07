# Agents

An agent is a named configuration — model, instructions, tools, skills — that
determines how Geenii handles a prompt.

## Defining an agent

Agents are markdown files with YAML frontmatter named `<name>.md`. The
markdown body is appended to the system instructions. Agents are loaded from
these directories, and each one sets the agent's `scope`:

| Directory | Scope |
|---|---|
| `$GEENII_WORKING_DIR/.geenii/agents` | `project` |
| `~/.geenii/agents` | `user` |
| `/var/geenii/agents` | `global` |
| `/etc/geenii/agents` | `global` |

[Plugins](../developer-guide/agents.md#plugins) can add agents too; a plugin
agent replaces an agent file with the same name.

`geenii agents list` and the HTTP server also load the agents of every
trusted project registered in the user settings (`projects`, see
[configuration.md](configuration.md)) from `<project>/.geenii/agents`, with
scope `project`. A `project` agent's `working_dir` is set to its project
directory (the directory containing `.geenii/agents`), overriding a value in
the frontmatter.

Each trusted project also has a default agent, `project-<project id>`, that
works in the project directory with the tools `read`, `write` and `bash` (only
`read` if the project is readonly). It needs no file; an agent file with its
name replaces it, and then decides about tools and `working_dir` itself. It
has all skills (`.geenii/skills`) and MCP servers (`.geenii/mcp.json`) of the
project, and may call all tools of these servers; in a readonly project it
has no MCP servers.

In the chat server, other project agents can list the skills and MCP servers of
their project in `skills` and `mcp_servers`; these win over global ones with the
same name.

Default agents can only be run in the HTTP server (and the web chat).
`geenii agents list` shows them, but `geenii agent -n project-…` can't run
them.

If two directories define the same agent name, which one wins is currently not
defined (the directories are iterated as a set).

```markdown
---
name: fm4-track-checker
description: Get information about the current music track playing on FM4
model: ollama:qwen3:8b
skills:
  - fm4-skills
tools:
  - python
  - display_desktop_notification
---

# Usage instructions

1. Fetch data using the scripts provided by the 'fm4-skills' skill.
2. Extract artist and track name.
3. Notify the user with 'display_desktop_notification'.
```

## AgentSpec fields

| Field | Type | Meaning |
|---|---|---|
| `name` | str, required | Agent name; must match how you address it (`-n <name>`) |
| `model` | str, required | Model ID as `provider:model` (e.g. `ollama:qwen3:8b`, `openai:gpt-4o-mini`) |
| `description` | str | Shown in listings; also used for automatic agent routing |
| `label` | str | Display label |
| `system` | str | Base system prompt (the markdown body is appended to it) |
| `tools` | list[str] | Tool names the agent is allowed to call. Listing `read`, `write` or `bash` loads the built-in tools |
| `skills` | list[str] | Skill names to load into the agent |
| `model_parameters` | dict | Reserved; not currently applied to requests |
| `scope` | `builtin` \| `global` \| `project` \| `user` | Set from the directory the file was loaded from (see above); a value in the frontmatter is overwritten. The built-in agents are `global` |
| `working_dir` | str | Directory the agent's tools (`bash`, `python`, `read`, `write`) run in; `read`/`write` may access files inside it. Set automatically for `project` agents (see above). Without it, each agent instance gets a fresh, empty temporary directory that is deleted when the agent goes away |
| `allowed_dirs` | list[str] | Reserved; stored and shown, but has no effect |
| `mcp_servers` | list[str] | Names of MCP servers (from `mcp.json`) whose tools are loaded; servers not listed are not loaded. Their tools (`mcp__<server>__<tool>`) must still be listed in `tools` to be callable |

Built-in agents always exist: `default` (`DEFAULT_COMPLETION_MODEL`; it hands
each conversation to the best-fitting configured agent), `chatgpt`
(`openai:gpt-4o-mini`) and `claude` (`anthropic:claude-opus-4-6`). A file with
the same name in an agents directory overrides it.

## Running an agent

```bash
# default agent
geenii agent "What is the capital of France?"

# named agent
geenii agent -n fm4-track-checker "What's playing right now?"

# override model and tools
geenii agent -m openai:gpt-4o-mini -t bash,python "List my Downloads"

# interactive mode
geenii agent -n my-agent -i "Hello"
```

See the [agent CLI reference](../cli-reference/agent.md) for all options.

## Listing and inspecting agents

```bash
geenii agents list
geenii agents inspect fm4-track-checker
```

See the [agents CLI reference](../cli-reference/agents.md) for details.

## Running an agent unattended

A [worker](workers.md) runs an agent in the background and answers the
messages sent to it, from you or from other agents:

```bash
geenii worker serve fm4-track-checker --approve python
geenii worker ask fm4-track-checker "What's playing right now?"
```

Agent names used with workers and agent mail must be lowercase letters,
digits, `-` and `_`.
