# Configuration

Configuration lives in two `.geenii/` directories, resolved at import time by
`geenii/config.py`:

1. `GEENII_WORKING_DIR` — the working directory (defaults to the current
   working directory). Project configuration is read from
   `$GEENII_WORKING_DIR/.geenii`.
2. `~/.geenii` in your home directory holds user-wide configuration. There is
   no `GEENII_DIR` variable any more; the project config directory is always
   `$GEENII_WORKING_DIR/.geenii`.
3. Three `.env` files are loaded automatically via python-dotenv:
   - `$GEENII_WORKING_DIR/.geenii/.env.local`, for local per-project
     settings you don't want to commit
   - `$GEENII_WORKING_DIR/.geenii/.env`, for per-project settings
   - `~/.geenii/.env` in your home directory, for settings shared by all
     projects (e.g. API keys)

   They act as defaults and never replace a variable that is already set.
   When the same variable is set in more than one place, this order applies:

   1. the shell / process environment (e.g. `OLLAMA_HOST=… geenii …`,
      `docker run -e`, CI secrets)
   2. the project `.env.local`
   3. the project `.env`
   4. `~/.geenii/.env`

   Any of the files may be missing. To let a `.env` value take effect, `unset` any
   variable of the same name in your shell first.

   `GEENII_WORKING_DIR` is resolved *before* the `.env` files are loaded, so
   it has to be set in the shell, not in a `.env`.
   All other variables below can go in any of these files.

## The `.geenii/` directory

```
.geenii/
├── .env                # environment variables (API keys etc.), auto-loaded
├── settings.json       # user settings (~/.geenii only)
├── mcp.json            # MCP server definitions
├── scheduler.json      # scheduled tasks (~/.geenii only; read by the geenii daemon)
├── services.json       # supervised services (~/.geenii only; read by the geenii daemon)
├── agents/             # one <name>.md per agent (see agents.md)
│   └── my-agent.md
├── skills/             # one directory per skill (see skills.md)
│   └── my-skill/
│       ├── SKILL.md
│       └── scripts/
├── mail.db             # agent mail and channels incl. the blackboard, SQLite (~/.geenii only, see workers.md)
├── workers/            # status files of running workers (~/.geenii only)
└── files/              # files agents share by id (~/.geenii only, see workers.md)
```

Agent mail, worker status files, shared files and the blackboard live in `GEENII_HOME`,
which defaults to `~/.geenii`; they are never read from the project
directory.

Which files are read from the project directory, from `~/.geenii`, or from
both is listed per feature: agents, skills, flows, apps and `mcp.json` are read
from both.

Logs, model catalogs and caches are not stored here. They go in
`GEENII_CACHE_DIR`, which defaults to `~/.cache/geenii` in your home
directory and is shared by all working directories. (The default used to be
`~/.geenii/.cache`; move that directory to keep existing logs, usage stats
and agent memory.) See
[Cache directory](#cache-directory) for its contents.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `GEENII_WORKING_DIR` | `os.getcwd()` | Base working directory |
| `GEENII_CACHE_DIR` | `~/.cache/geenii` | Cache and log directory (in the user's home, shared by all working directories) |
| `GEENII_CACHE_DISABLED` | `false` | Set `true` to disable the function cache (see [Caching](#caching)) |
| `GEENII_HOME` | `~/.geenii` | Folder for agent mail, worker status files and the blackboard ([workers](workers.md)); read on every use. Other `~/.geenii` files don't move |
| `GEENII_MCP_INIT_TIMEOUT` | `30` | Seconds to wait for an MCP server's `initialize` handshake ([MCP](../developer-guide/mcp.md)) |
| `GEENII_MCP_AUTOLOAD` | `true` | The HTTP server discovers all MCP servers' tools in the background at startup; with `false`, a server loads only when an agent needs it |
| `GEENII_MCP_LOAD_CONCURRENCY` | `4` | Number of MCP servers discovered at the same time |
| `GEENII_MCP_AGENT_WAIT_TIMEOUT` | `90` | Seconds an agent waits in total for its MCP servers that are still loading |
| `GEENII_MCP_RETRY_COOLDOWN` | `60` | Seconds before an MCP server whose discovery failed is tried again |
| `GEENII_SOCKET` | `$GEENII_CACHE_DIR/geeniid.sock` | Unix socket of the geenii daemon ([daemon](../cli-reference/daemon.md)); `GEENII_PM_SOCKET` is still read when it isn't set |
| `GEENII_SERVER_SOCKET` | _(not set)_ | Unix socket for `geenii server start --uds` ([server](../cli-reference/server.md)) |
| `GEENII_PROC_EVENTS_KEEP_MONTHS` | `12` | Months of `proc-events-*.log` files kept; older ones are removed when the daemon starts (`0` keeps all) |
| `GEENII_PM_GC_MAX_AGE` | `604800` (7 days) | Default minimum age, in seconds, of finished processes removed by `geenii pm gc` |
| `GEENII_APPROVE` | `none` | Default tool approval policy of `geenii worker serve`: `none`, `all` or a comma-separated list of tool names |
| `GEENII_SERVER_HOST`, `GEENII_SERVER_PORT` | `127.0.0.1`, `33311` | Address of the HTTP server (`geenii server`) |
| `GEENII_WWW_DIR` | _(not set)_ | Folder of static files the HTTP server serves at `/`; nothing is served when not set |
| `GEENII_APPS_INSTALL_DIR` | `~/.geenii/apps` | An extra folder searched for apps, besides `~/.geenii/apps` and the project's `.geenii/apps` |
| `OLLAMA_HOST` | `http://localhost:11434` | Ollama API endpoint |
| `OLLAMA_API_KEY` | _(empty)_ | Bearer token for Ollama (needed for Ollama Cloud) |
| `OPENAI_API_KEY` | _(empty)_ | OpenAI API key; the OpenAI provider counts as "configured" only when set |
| `ANTHROPIC_API_KEY` | _(empty)_ | Anthropic API key; the Anthropic provider counts as "configured" only when set |
| `DEV_MODE` | `0` | When `1`, `geenii info` includes the full process environment in its report |

Values are read once at import time; changing them requires restarting the process.

## Model defaults

| Environment variable | Default | Used for |
|---|---|---|
| `GEENII_DEFAULT_COMPLETION_MODEL` | `ollama:gemma4:latest` | Text completion: the `default` agent and agents without a `model` |
| `GEENII_DEFAULT_IMAGE_GENERATION_MODEL` | `openai:dall-e-2` | Image generation |
| `GEENII_DEFAULT_AUDIO_TRANSCRIPTION_MODEL` | `openai:whisper-1` | Speech to text |
| `GEENII_DEFAULT_AUDIO_TRANSLATION_MODEL` | `whisper:whisper-1:latest` | Audio translation |
| `GEENII_DEFAULT_AUDIO_GENERATION_MODEL` | `hf:llama-2:latest` | Text to speech |

Agents set their own completion model with the `model` field in their
definition file; `geenii agent --model` overrides it for one run. Run
`geenii models list` to see the models your providers offer.

## `settings.json` — user settings

`~/.geenii/settings.json`, read by `config.read_user_settings()`. Recognized keys and their defaults:

```json
{
  "theme": "system",
  "notifications": true,
  "language": "en-US",
  "environment": {},
  "skill_dirs": [],
  "projects": {},
  "allowed_project_roots": [],
  "plugin_dirs": [],
  "cors": {
    "allow_origins": [
      "http://localhost:33311",
      "tauri://localhost",
      "http://tauri.localhost",
      "http://localhost:1430"
    ],
    "allow_origin_regex": "^(geenii://[A-Za-z0-9.-]+|http://geenii\\.localhost|http://localhost(:[0-9]+)?)$",
    "allow_methods": ["*"],
    "allow_headers": ["*"],
    "allow_credentials": false
  }
}
```

- **`skill_dirs`** — extra directories to search for skills, appended to the
  default skill search paths (see [skills.md](../developer-guide/skills.md)).
- **`allowed_dirs`** — extra directories (absolute paths) that the `read` and
  `write` tools and the `filestore_upload` / `filestore_download` tools may
  access, besides the agent's working directory and `GEENII_WORKING_DIR`.
  Not set by default.
- **`plugin_dirs`** — directories of user plugins: each importable package in
  them is loaded at runtime and can add agents and tools (see
  [plugins](../developer-guide/agents.md#plugins)). Plugin code runs with the
  full privileges of the geenii process.
- **`projects`** — project directories, keyed by absolute path (symlinks are
  resolved; relative paths and `~` are ignored with a warning), e.g. `{"/path/to/project/dir": {"trusted": true}}`. Checked with
  `config.is_project_dir(path)` and `config.is_project_dir_trusted(path)` (exact
  match); a project is only trusted when `trusted` is exactly `true`.
  `config.project_paths()` lists the configured project directories
  (`trusted_only=True`: only the trusted ones). Agents are only loaded from
  trusted projects. With `"readonly": true`, the HTTP API doesn't write files
  in the project (any value other than `false` or `null` counts as readonly);
  agent tools don't check it, but the project's default agent only gets the
  `read` tool. `config.is_in_readonly_project(path)` tells
  whether a path is in such a project.
  `config.get_project_dir(path)` returns the project directory containing `path`
  (the innermost one for nested projects), or `None`.
- **`allowed_project_roots`** — directories in which projects can be added
  over the HTTP API (the web interface), e.g. `["~/workspaces"]`: the roots
  themselves and everything below them. Absolute paths or `~`; symlinks are
  resolved, and relative paths are ignored with a warning. Empty or missing:
  no projects can be added that way. Doesn't affect projects that are already
  in `projects`, or added there by hand.
- **`apps`** — per-app settings written by the geenii daemon
  (`geenii apps enable|disable|autostart`, the UI console), keyed by app
  directory: `{"/path/to/app": {"enabled": true, "autostart": true}}`. Apps
  without an entry are disabled. See
  [apps.md](../developer-guide/apps.md#app-settings).
- **`cors`** — CORS settings of the HTTP server (`geenii server`), passed to
  Starlette's `CORSMiddleware`. Read once at server start, so restart the server
  after changing it. Any key left out keeps its default (shown above), and an
  invalid value falls back to its default with a warning. `allow_origins` takes
  full origins (`scheme://host[:port]`, e.g. `http://localhost:1430`), and `"*"`
  allows every origin. `allow_origin_regex` matches origins by regular
  expression (e.g. `"^moz-extension://.*$"`). The defaults allow the server itself
  (`http://localhost:33311`, also the Firefox sidebar), the desktop app
  (`tauri://localhost` on macOS and Linux, `http://tauri.localhost` on Windows)
  and the desktop app's Vite dev server (`http://localhost:1430`). The default
  `allow_origin_regex` allows the desktop app's sites served by its `geenii:`
  scheme (`geenii://localhost`, `http://geenii.localhost` on Windows) and
  `http://localhost` on any port (`http://localhost:*`); set it to `null` to turn
  that off. Setting `allow_origins` or `allow_origin_regex`
  replaces the default, so keep the entries you still need.
  Any other browser client served from another origin must be added here.
- **`userSettings`** — settings of the web UI, by namespace:
  `{"<namespace>": {...}}`. Written by the UI through the server's
  `/settings/user` routes (see [server.md](../developer-guide/server.md#endpoints));
  not used by the core library.
- `theme`, `notifications`, `language`, `environment` are reserved for the
  UI/server. Example configs in the wild may contain additional keys
  (`providers`, `defaultProvider`, `skillRepositories`); these are currently
  ignored by the core library.

If the file is missing or malformed, defaults are used.

## `mcp.json` — MCP servers

Standard `mcpServers` map, passed to [fastmcp](https://github.com/jlowin/fastmcp)'s
`MCPConfig`. Both stdio (command) and HTTP (url) transports are supported:

```json
{
  "mcpServers": {
    "duckduckgo": {
      "type": "stdio",
      "command": "docker",
      "args": ["run", "--rm", "-i", "mcp/duckduckgo"],
      "environment": {}
    },
    "my_http_server": {
      "url": "http://localhost:8000/mcp"
    }
  }
}
```

At agent initialization the servers listed in the agent's `mcp_servers` are
contacted and their tools are registered under the name
`mcp__<server>__<tool>` (results cached for 1 hour).
See [tools.md](../developer-guide/tools.md).

Geenii uses the current MCP protocol version by default. For a server that
only speaks an older protocol version, add `"legacy": true` to its entry:

```json
"old_server": { "command": "old-mcp-server", "legacy": true }
```

To keep secrets out of individual entries, put them in a top-level `env` map
and refer to them as `${NAME}` in `command`, `url`, `args`, and `env` or
`headers` values:

```json
{
  "env": { "API_TOKEN": "…" },
  "mcpServers": {
    "my_http_server": {
      "url": "http://localhost:8000/mcp",
      "headers": { "Authorization": "Bearer ${API_TOKEN}" }
    }
  }
}
```

The values are filled in when geenii connects to the server. A name with no
value is left as written. Values come only from this `env` map, not from your
shell environment.

You can also add, edit and delete servers in the web UI under
Console → Configure → MCP. Those changes are saved to `~/.geenii/mcp.json`;
servers defined in the project's `.geenii/mcp.json` can't be changed there.

## `scheduler.json` — scheduled tasks

Only read from `~/.geenii/scheduler.json` in your home directory, not from the
project directory: there is one daemon per user, whatever directory it was
started from. A `scheduler.json` in a project's `.geenii` is ignored (the
daemon logs a warning). Read by the geenii daemon at startup (`geenii daemon start`). See
[scheduler.md](scheduler.md) for the format and semantics.

## `services.json` — supervised services

Only read from `~/.geenii/services.json` in your home directory, like
`scheduler.json`. Long-running processes that the geenii daemon starts at startup and restarts
when they exit. Manage the file with `geenii supervisor add/remove/list`; after
editing it by hand, run `geenii supervisor reload`. See the
[supervisor CLI reference](../cli-reference/supervisor.md#servicesjson) for
the format.

## Logs

Everything under `$GEENII_CACHE_DIR/logs/`:

- `ai-YYYY-MM-DD.log` — JSONL of every chat completion request and response.
  Note this includes full prompts and tool results; treat as sensitive.
- `ai-usage-YYYY-MM.log` — JSONL per-call usage (provider, model, context id,
  token counts, durations).
- `tool-use-YYYY-MM-DD.log` — JSONL of every tool call made by agents,
  `geenii tools call` and the server's tool endpoint: caller, tool, arguments,
  env (values of names containing `password`, `secret`, `api_key` or `token`,
  or with a `_`-separated part `pass`, `passwd` or `pat`, e.g. `GH_PAT`, are
  redacted), working directory and result. Treat as sensitive.
- `geenii-<command>.log` (e.g. `geenii-agent.log`, `geenii-daemon.log`) —
  rotating application logs, one per CLI command (`GEENII_LOG_NAME`
  overrides the name; `GEENII_LOGGING=rich` disables the file).

See the [logging developer guide](../developer-guide/logging.md) for the
complete list.

## Cache directory

`GEENII_CACHE_DIR` (default `~/.cache/geenii`) holds caches, logs and other
runtime state. It is shared by all working directories.

| Path | Contents |
|---|---|
| `cache.sqlite` (+ `-wal`, `-shm`) | the function cache (see [Caching](#caching)) |
| `logs/` | AI request log, usage log, tool-use log, application logs (see [Logs](#logs)) |
| `ollama.models.json`, `openai.models.json` | snapshot of the last model listing |
| `agents/<name>/memory.<context_id>.{jsonl,db}`, `agents/<name>/last_context_id` | agent conversation memory |
| `processes/<pid>/` | process manager output (removed by `geenii pm gc`) |
| `sandboxes/<id>/Dockerfile` | generated sandbox images |
| `tts/` | text-to-speech output |
| `geeniid.sock` | daemon socket (default path) |

Deleting the whole directory loses agent memory and logs, not just caches.

## Caching

Some slow lookups are cached on disk in `$GEENII_CACHE_DIR/cache.sqlite`,
shared by the CLI, the HTTP server and the daemon:

| What | Cached for | Effect |
|---|---|---|
| Model listing (`geenii models`, `GET /ai/models`) | 1 hour | A model you have just pulled into Ollama can take up to an hour to show up |
| Tool lists of MCP servers | 1 hour (only non-empty lists) | New or changed tools of an MCP server show up after an hour, after changing the server's entry in `mcp.json`, or after a reload |

To bypass the cache:

- set `GEENII_CACHE_DISABLED=true` in the environment or a `.env` file, or
- pass `--no-cache` to a single CLI run: `geenii --no-cache models list`.

To clear it, delete `$GEENII_CACHE_DIR/cache.sqlite` and the `-wal` / `-shm`
files next to it. There is no CLI command for that.

A running process also keeps MCP connections and the parsed `mcp.json` in
memory. After editing `mcp.json` by hand, restart the process (for example
the HTTP server) to pick up the changes. Changes made in the web UI or through
the HTTP API are applied right away, except for agents that are already
running: they keep their tools until they are started again.
