# MCP Servers

Geenii is an [MCP](https://modelcontextprotocol.io) **client**. It connects to
the MCP servers declared in `mcp.json` and uses them in three places:

| Where | What it does with MCP |
|---|---|
| Agents | Tools from the servers in an agent's `mcp_servers` become callable tools (`mcp__<server>__<tool>`) |
| CLI | `geenii mcp server …` lists servers and inspects, calls and downloads from them |
| HTTP server | `/api/v1/mcp/…` lists, adds, edits and deletes servers, fetches a server's tools and calls them. MCP tools also show up in `/api/v1/tools/` |

Geenii does not host an MCP server itself, and does not use MCP prompts.

## Configuration

Servers are declared in a standard `mcpServers` map. Two files are read, and
later entries win when a server name is in both:

1. `~/.geenii/mcp.json` (user-wide, the **root** file, `get_root_mcp_config_path()`)
2. `$GEENII_WORKING_DIR/.geenii/mcp.json` (project)

`get_mcp_config_paths()` returns both, in merge order. A missing file logs a
warning, and a file with invalid JSON logs an error. In both cases it's
skipped. Besides `mcpServers`, each file may have a top-level `env` map of
values for `${VAR}` placeholders (see [Variable expansion](#variable-expansion)),
merged the same way. The format is in
[configuration.md](../user-guide/configuration.md#mcpjson--mcp-servers).

Each entry is passed unchanged to fastmcp's `MCPConfig`, except for one
geenii-only key: `"legacy": true`. It is removed before the entry reaches
fastmcp, and it switches the client to `mode="legacy"` for servers that only
support an older protocol version. The default is `mode="auto"`.

| Key | Meaning |
|---|---|
| `type` | `stdio` or `http`. Optional: the HTTP API guesses it from `command` / `url` when it's missing |
| `command`, `args`, `env` | stdio transport: the process to start and its environment |
| `url`, `headers` | HTTP transport |
| `legacy` | Use the legacy protocol mode (geenii-only) |

`get_mcp_config()` reads the files once per process. `get_mcp_config(reload=True)`
reads them again. Reloading on its own does **not** replace clients that are
already cached (see [Clients and connections](#clients-and-connections)).
Writes through the API do, for the server they change.

### Variable expansion

String values may contain `${VAR}` placeholders:

```json
{
  "env": {"GITHUB_TOKEN": "ghp_…"},
  "mcpServers": {
    "github": {
      "url": "https://api.githubcopilot.com/mcp/",
      "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"}
    }
  }
}
```

`get_mcp_config_for_server(name, compile=True)` returns a **copy** of the entry
with the placeholders replaced by values from the merged top-level `env` map.
The cached config and the files keep
the placeholders. `get_mcp_client_for_server()` uses the compiled entry, so
clients connect with real values.

- Expanded in: `command`, `url`, each item of `args`, and the values of `env`
  and `headers`. Other keys and non-string values are left as they are.
- Names match `\w+` (letters, digits, `_`). A name without a value stays as the
  literal `${NAME}`; it isn't an error.
- Values come only from the `env` map in `mcp.json`, not from the process
  environment.

### Writing the config

The API writes only the **root** file. The project file is never changed.

| Function | Effect |
|---|---|
| `read_root_mcp_config()` | The root file as-is. A missing file reads as `{"mcpServers": {}}` |
| `write_root_mcp_config(data)` | Writes the root file atomically (temp file + `os.replace`), creating `~/.geenii/` if needed, then reloads the merged config |
| `save_mcp_server_config(name, cfg)` | Adds or replaces one entry, keeping the other top-level keys such as `env` |
| `delete_mcp_server_config(name)` | Removes one entry. Returns `False` if the root file doesn't have it |

Saving or deleting closes and drops the server's cached client, so its next
use connects with the new config. Entries are written as sent, with any
`${VAR}` placeholders kept.

| Environment variable | Default | Effect |
|---|---|---|
| `GEENII_MCP_INIT_TIMEOUT` | `30` | Seconds fastmcp waits for a server's `initialize` handshake |
| `GEENII_MCP_AUTOLOAD` | `true` | The HTTP server starts discovering all servers' tools in the background at startup. With `false`, a server is only loaded when an agent needs it or it is reloaded |
| `GEENII_MCP_LOAD_CONCURRENCY` | `4` | Number of servers discovered at the same time |
| `GEENII_MCP_AGENT_WAIT_TIMEOUT` | `90` | Seconds an agent waits, in total, for its servers that are still loading. A server not ready by then is skipped, and the agent starts without its tools |
| `GEENII_MCP_RETRY_COOLDOWN` | `60` | Seconds before a server whose discovery failed is tried again, the next time its tools are requested |

## Clients and connections

`McpClient(server_name, server_config)` wraps fastmcp's `Client`, which is
async-only. Every public method runs its coroutine on the shared async bridge
loop (`run_sync`, `utils/async_bridge.py`). This keeps each connection on one
event loop, whichever thread calls it.

- **Connection:** the client connects lazily, on the first call, and the
  connection stays open until `close()`. For a stdio server, the server process
  runs for as long as the connection is open.
- **List cache:** the results of `list_tools()`, `list_resources()` and
  `list_prompts()`, and resource reads, are cached for the client's lifetime.
  `info()` (capabilities, tools and resources) is cached too.
- **Methods:** `info()`, `list_server_capabilities()`, `list_tools()`,
  `list_resources()`, `list_prompts()`, `call_tool(name, args)`,
  `get_resource_content(uri)` and `download_resource(uri, path, overwrite)`.
  Only single-part text or blob resources are supported.
- **Handlers:** progress notifications are printed to stdout.

There are two ways to get a client:

| How | Lifetime | Used by |
|---|---|---|
| `get_mcp_client_for_server(name)` | One cached client per server name for the whole process. `close_mcp_clients()` closes them all (it runs at exit) | `McpTool.invoke()`, the HTTP routes, the CLI |
| `McpClient(name, conf)` directly | Short-lived, closed right after use | `read_mcp_server_tools()` (discovery) |

So the first listing of a server's tools at startup starts the server once, and
the first tool call starts it a second time, on its own long-lived connection.

## MCP tools

Discovery:

1. `read_mcp_server_tools()` fetches `tools/list` through a short-lived client,
   and tries once more after a second if that fails. It raises if the server
   isn't configured or can't be reached. The result is cached for one hour with
   `@cached(ttl=3600, cache_if=bool)`, keyed by server name. Empty results and
   failures are not cached.
2. `registry.register_mcp_tools()` registers one `McpTool` per tool, named
   `mcp__<server>__<tool>`. It uses the tool's `description` and `input_schema`.

### Background loading

Starting a server can take minutes, for example when `docker run` has to pull
its image first. So discovery goes through one process-wide `McpToolLoader`
(`get_mcp_loader()` in `geenii/mcp_loader.py`):

- **One discovery per server:** `ensure(name)` returns the server's
  discovery as a `Future`, and starts it on the loader's thread pool
  (`GEENII_MCP_LOAD_CONCURRENCY` workers) if it isn't running or done yet.
  Everyone who needs the server waits on the same future, so a server that is
  still starting is never started a second time.
- **Status:** each server is `pending` (not requested yet), `queued`
  (waiting for a free worker), `loading`, `ready` or `failed`, with
  its tool count, last error, attempts and timestamps (`status()`).
- **Retries:** a failed server is tried again on the next `ensure()`, once
  `GEENII_MCP_RETRY_COOLDOWN` seconds have passed.
- **Attached registries:** `attach(registry)` keeps a registry up to date.
  Each server's tools are added as soon as it is ready, and replaced or
  removed when it is reloaded, fails or is forgotten.
- **Reload:** `reload(name)` drops the cached tool list and discovers the
  server again. A discovery that is overtaken by a reload is ignored when it
  finishes. `forget(name)` drops a server and its tools.
- **Waiting:** `register_into(registry, names, timeout)` waits for the given
  servers, up to `timeout` seconds in total, and registers the tools of those
  that are ready. Servers that failed or are still loading are skipped with a
  log message.

`init_mcp_server_tools(registry, server_names=None, timeout=None)` is
`register_into()` on the shared loader. Callers:

- **HTTP server:** at startup the app's `tool_registry` gets the built-in tools
  only, is attached to the loader, and the loader starts discovering **all**
  configured servers (unless `GEENII_MCP_AUTOLOAD=false`). Startup doesn't
  wait: MCP tools show up in `/api/v1/tools/` as servers become ready.
  Shutdown cancels queued discoveries; running ones finish in their threads.
- **Agents:** `init_agent()` passes the agent spec's `mcp_servers` with
  `GEENII_MCP_AGENT_WAIT_TIMEOUT`, so an agent only gets tools from the servers
  it lists, and none without `mcp_servers`. A server already loaded by the
  startup preload is used as is; one still loading is waited for.
- **CLI:** `geenii tools` waits for all servers, with no timeout.

`McpTool.invoke()` calls the tool through the cached client and maps the
`CallToolResult` to a `ToolCallResult`:

| `ToolCallResult` field | Source |
|---|---|
| `text` | The first content item, if it's `TextContent` |
| `structured_content` | The result's `structured_content`, or else `text` parsed as JSON |
| `is_error` | The result's `is_error` flag. `True` for any other result type |

Exceptions are not re-raised. They become
`ToolCallResult(text=str(e), structured_content={"error": str(e)}, is_error=True)`.
For tool-use logging, HITL and filtering, MCP tools go through the same
machinery as every other tool (see [tools.md](tools.md)).

### MCP servers of projects

[Project agents](agents.md#project-agents) also use the servers in their
project's `.geenii/mcp.json` (`geenii/project_mcp.py`). These are kept apart
from the global config: two projects can use the same server name, and their
tools are never added to the server's `tool_registry`, the `/mcp` routes or the
CLI.

- **Config:** `projects.mcp_server_configs(project)`. `${VAR}` is expanded with
  the `env` of `~/.geenii/mcp.json` and of the project's file (which wins).
  Stdio servers run in the project directory (a relative `cwd` is relative to
  it), with `keep_alive: false` unless it is set, so that closing the client
  stops the process. Invalid servers, and names with other characters than
  letters, digits, `-` and `_`, are skipped with a warning.
- **Discovery:** `register_tools()` uses its own `McpToolLoader`, keyed by the
  project, name and config, so a changed config is discovered again. The tools
  (`ProjectMcpTool`, named `mcp__<server>__<tool>`) are not cached on disk.
- **Clients:** `get_client()` reads the config for every tool call. It replaces
  the client if the config changed, and refuses if the project is no longer
  trusted. Untrusting or removing a project through the API closes its clients;
  all are closed when the server shuts down.

## CLI

```bash
geenii mcp server list                          # name, transport, command/url
geenii mcp server inspect <server>              # the raw config entry as JSON
geenii mcp server info <server>                 # capabilities, tools, resources
geenii mcp server tools <server>                # tools/list result
geenii mcp server tool_info <server> <tool>     # one tool definition
geenii mcp server tool_exec <server> <tool> -a key=value
geenii mcp server tool_exec <server> <tool> -j '{"key": "value"}'
geenii mcp server resource <server> <uri> [--download] [--overwrite]
```

`resource --download` saves to `$GEENII_CACHE_DIR/mcp/<server>/r/<path>`, where
`<path>` is the part of the URI after `://`, or else an MD5 hash of the URI.
Every option is in the [CLI reference](../cli-reference/mcp.md).

## HTTP API

The routes are in `server/mcp_routes.py`, mounted under `/api/v1` with the same
`dep_current_user` dependency as the other route modules. The endpoints are
sync functions, so FastAPI runs them in its threadpool, where blocking MCP
calls don't stall the event loop.

| Method & path | Body | Response |
|---|---|---|
| `GET /mcp/servers?reload=false` | — | Array of server summaries, in config order. `reload=true` reads `mcp.json` again first |
| `POST /mcp/servers` | `{"name": str, "config": {…}}` (`McpServerCreateRequest`) | `201` with the new server's summary. Adds the entry to the root `mcp.json` |
| `GET /mcp/servers/{name}` | — | Summary merged with `McpClient.info()`: `server_capabilities`, `tools`, `resources`. Connects to the server (starts it, for stdio) |
| `GET /mcp/servers/{name}/config` | — | The full `mcp.json` entry (merged config), with `env` and `headers` values masked. Doesn't connect |
| `PUT /mcp/servers/{name}` | The full entry (`{…}`) | The updated summary. Replaces the entry in the root `mcp.json` |
| `DELETE /mcp/servers/{name}` | — | `204`. Removes the entry from the root `mcp.json` and the server's tools from the app's `tool_registry` |
| `GET /mcp/status` | — | Load status of every configured server: `name`, `state` (`pending`, `queued`, `loading`, `ready`, `failed`), `tool_count`, `error`, `attempts`, `started_at`, `finished_at` |
| `GET /mcp/servers/{name}/status` | — | The same for one server |
| `POST /mcp/servers/{name}/reload` | — | `202` with the server's status. Discovers its tools again in the background, bypassing the cache |
| `POST /mcp/servers/{name}/tool/call` | `{"tool_name": str, "arguments": {}}` (`MCPToolCallRequest`) | The raw MCP `CallToolResult` as JSON (`content`, `structured_content`, `is_error`, …) |

Errors use the standard Problem body (see [server.md](server.md#errors)):

| Status | When |
|---|---|
| `400` | Create: the name isn't `[A-Za-z0-9_-]+`. Create/update: the entry has neither `command` nor `url`, `args` isn't a list of strings, `env` / `headers` isn't an object of strings, or a value is `********` with no stored value to keep |
| `404` | The server name isn't in the config |
| `409` | Create: the name is already in the merged config. Update/delete: the server exists, but only in the project `mcp.json`, which the API doesn't write |
| `502` | Connecting to the server or calling the tool raises |

**Masked values:** `GET …/config` returns every `env` and `headers` value as
`********`. In a `PUT` body, a value of `********` means "keep the stored
value" for that key, so a client can send an entry back without knowing its
secrets. Keys left out of the body are removed. The same placeholder in a
`POST` body is rejected, since there's nothing stored yet.

A **server summary** has this shape:

```json
{
  "name": "duckduckgo",
  "type": "stdio",
  "url": null,
  "command": "docker",
  "args": ["run", "--rm", "-i", "mcp/duckduckgo"],
  "env": {"API_KEY": "********"}
}
```

`env` **values** are masked, because they often hold secrets. `headers` and any
other keys are left out. The full entry, with `env` and `headers` masked, is at
`GET /mcp/servers/{name}/config`; the CLI `inspect` command shows it unmasked.

All JSON from the MCP SDK is snake_case (`input_schema`, `output_schema`,
`structured_content`, `is_error`), because it's produced by `model_dump()`
without aliases. Clients have to use the same names.

These endpoints call the server directly, through the cached client. This
differs from `POST /tools/mcp__<server>__<tool>/execute`, which goes through
`McpTool` and `invoke_tool()`: that one maps the result to a `ToolCallResult`
and writes a tool-use log entry. The `/mcp` tool call writes no tool-use log.

## Limitations

- **Hand edits of `mcp.json`:** `GET /mcp/servers?reload=true` updates the
  server list, but tool calls and `GET /mcp/servers/{name}` keep using the old
  connection and config until the process restarts. Changes made through the
  API take effect right away.
- **Project file wins:** a server defined in both files is read from the
  project `mcp.json`. Updating it through the API changes the root file, which
  has no effect until the project entry is removed.
- **Running agents aren't updated:** adding, changing or deleting a server
  doesn't change the tools of agents that are already running.
- **Tool lists don't refresh:** a server's new or changed tools don't show up
  until the process restarts or the server is reloaded with
  `POST /mcp/servers/{name}/reload`.
- **Slow first request:** the first `GET /mcp/servers/{name}` for a stdio
  server starts the server process (for example `docker run`) and can take up
  to `GEENII_MCP_INIT_TIMEOUT` seconds.
- **Slow shutdown:** a discovery that is already running can't be cancelled,
  so a server that is still starting can delay process exit until it finishes
  or times out.
- **Only the first content item:** an MCP tool called by an agent or through
  `/tools/…/execute` returns only the first content item, if it is text.
  Images, multiple text parts and embedded resources are dropped. The `/mcp`
  tool call route returns them all.
