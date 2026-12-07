# Logging

Geenii writes logs through two separate mechanisms:

1. **Python `logging`** — the usual `logger = logging.getLogger(__name__)`
   messages, configured once per process by `geenii.logs.init_logging()`.
   Goes to the console and to a rotating file per process.
2. **Structured JSONL logs** — append-only files for AI requests, model
   usage, tool calls, agent events and process events. They are written
   directly, bypassing `logging`, so log levels and `GEENII_LOGGING` have no
   effect on them.

On top of that, captured **process output** (stdout/stderr of child
processes and services) lives in its own files or in memory.

## Where everything goes

All paths are relative to `$GEENII_CACHE_DIR` (default `~/.cache/geenii`),
unless stated otherwise.

| File | Format | Written by | When | Rotation / retention |
|---|---|---|---|---|
| `logs/<log-name>.log` | text | Python `logging` (root handlers) | every log record ≥ INFO in that process | rotating, 10 MB × 10 backups |
| `logs/ai-YYYY-MM-DD.log` | JSONL | `geenii.ai` | every chat completion request/response, every failed completion, and every provider call of the OpenAI and Ollama providers | new file per local day; never deleted |
| `logs/ai-usage-YYYY-MM.log` | JSONL | `geenii.ai` | every chat/text completion, successful or failed | new file per UTC month; never deleted |
| `logs/tool-use-YYYY-MM-DD.log` | JSONL | `geenii.tools` | every tool invocation through `geenii.tools` (agents, `geenii tools call`, the server's tool endpoint) | new file per local day; never deleted |
| `logs/<agent>-YYYY-MM-DD.log` | JSONL | the agent runtime | agent lifecycle events (see below) | new file per local day; never deleted |
| `logs/proc-events-YYYY-MM.log` | JSONL | `geenii.proc_events` | process runs and control actions of the process manager, scheduler and supervisor | new file per UTC month; files older than `GEENII_PROC_EVENTS_KEEP_MONTHS` (default 12) are pruned when the daemon starts |
| `logs/server.log` | raw console output | `geenii server start --detach` | stdout/stderr of a detached server | appended; never rotated |
| `processes/<run-id>/stdout.log`, `stderr.log` | raw output | process manager | output of every process it starts (incl. scheduler `cmd` tasks) | scheduler keeps the last 10 runs per task; others until `pm cleanup` / `pm gc` |
| *(memory)* supervisor log buffer | `LogEvent` | `geenii.supervisor` | service and `run()` job output | ring buffer of 400 lines per service; lost on daemon restart |
| `<OS app log dir>/server.log`, `daemon.log` | raw output | desktop app | stdout/stderr of the server and daemon it spawns | appended; never rotated |

The OS app log dir of the desktop app is e.g.
`~/Library/Logs/io.geenii.desktop/` on macOS.

## 1. Python logging (`geenii/logs.py`)

### Setup

`init_logging(log_name=None, force=False)` configures the **root** logger with
`logging.basicConfig`, at level `INFO`. The handlers depend on the
`GEENII_LOGGING` environment variable:

| `GEENII_LOGGING` | Handlers | Format |
|---|---|---|
| `plain` (default) | stderr + rotating file `logs/<log-name>.log` | `%(asctime)s [%(levelname)s] %(name)s: %(message)s` |
| `rich` | Rich console handler only — **no log file** | `%(name)s: %(message)s` with Rich's time/level/path columns |

The file name is `GEENII_LOG_NAME`, else the `log_name` argument, else
`geenii`. It is sanitised to a plain basename (anything outside
`[A-Za-z0-9_.-]` becomes `-`, leading dots are stripped).

Without `force=True`, `init_logging` is a no-op once the root logger has
handlers (`basicConfig` semantics).

### Log file per command

| Entry point | Resulting file |
|---|---|
| `geenii <subcommand> …` | `geenii-<subcommand>.log`: `geenii-agent.log`, `geenii-scheduler.log`, `geenii-server.log`, `geenii-daemon.log`, … |
| `geenii` without a subcommand | `geenii.log` |
| `geenii-daemon` | `geenii-daemon.log` |
| the server module run directly by uvicorn | `geenii-server.log` |

Set `GEENII_LOG_NAME` to override the name, e.g. in a scheduled task's `env`
to give one task its own log file.

### Levels

- The root level is always `INFO`.
- `geenii --log-level LEVEL …` sets the level of the `geenii` and `httpx`
  loggers only. Third-party loggers stay at `INFO`.
- uvicorn (`geenii server start`) runs with `log_level="info"` and its
  default log config. Its lines (incl. access logs) show on the console, and
  in `logs/server.log` for a detached server, but not in `geenii-server.log`.

### Notable log content

Most modules log at `INFO`/`WARNING`/`ERROR` as you would expect. A few are
worth knowing because they are verbose or may contain sensitive data:

- **Tool calls**: `INFO` before every invocation with args, env (redacted,
  see below) and cwd, and `INFO` with the **full result** after it; `ERROR`
  on failure.
- **Providers**: one `INFO` line per completion with model and options (e.g.
  `OLLAMA: Generating chat completion model=…`).
- **Supervisor**: every line of service output is also logged at `INFO` as
  `[<name>][<tag>] <msg>`. In the daemon this puts all service output into
  `geenii-daemon.log`.
- **Scheduler**: task start, completion, timeout (`ERROR`), failure
  (`exception`), and skipped/invalid config entries.

## 2. Structured JSONL logs

All of these append one JSON object per line. They are written regardless of
the logging configuration and are never rotated by size.

Timestamps differ per log: local time without timezone (`tool-use`, the date
in `ai-` file names), Unix float (agent log), UTC with offset (usage log,
process events).

### AI request log — `ai-YYYY-MM-DD.log`

Each line is `{"<key>": <data>}`:

| Key | When |
|---|---|
| `completion.request` | before every chat completion |
| `completion.response` | after a successful chat completion |
| `completion.error` | failed chat or text completion (`model`, `context_id`, `error`) |
| `provider.completion` | OpenAI and Ollama providers, right before the API call: model, full input messages, tool definitions, options |

Entries contain full prompts, tool results and model output: treat the file
as sensitive. Text completions are not request/response-logged, only their
errors.

### AI usage log — `ai-usage-YYYY-MM.log`

One line per chat or text completion, including failed ones (with empty
`usage` and `error` set). Fields: `timestamp` (UTC ISO with offset),
`provider`, `context_id`, `model`, `source`, `task`, `usage`,
`usage_version`, `error`. The month in the file name is the UTC month of
`timestamp`.

Read by the usage statistics and the agents' `/usage` command. See
[Usage Tracking](usage-tracking.md) for details.

### Tool-use log — `tool-use-YYYY-MM-DD.log`

One line per tool invocation, successful or failed. Fields: `timestamp`,
`caller_id`, `tool`, `args`, `env`, `cwd`, `result` (the `ToolCallResult` as
a dict, or `{"exception", "traceback"}`).

In `env`, values of names containing `password`, `secret`, `api_key` or
`token`, or with a `_`-separated part `pass`, `passwd` or `pat`, plus the
tool's declared secret keys, are redacted. `args` and `result` are **not**
redacted.

### Agent event log — `<agent-name>-YYYY-MM-DD.log`

Fields: `agent`, `context_id`, `event`, `data`, `timestamp`. Events:

| Event | When |
|---|---|
| `agent.init` | start of a run, with the agent's `to_dict()` |
| `agent.message` | the incoming user message |
| `agent.task` | each task taken from the queue |
| `agent.task_result` | each result a task yields |
| `agent.max_tasks` | the task limit was hit |
| `agent.request_tool_execution` | the agent asks to execute a tool |
| `agent.load_skill` / `agent.unload_skill` | skill (un)loaded |

The agent name is used as is in the file name, in the same `logs/` directory
as the other logs. Avoid agent names such as `ai` or `tool-use`.

### Process event log — `proc-events-YYYY-MM.log`

One line per process event of the process manager (`pm`), the scheduler and
the supervisor. Fields: `ts` (UTC, ms), `component`, `event`, `name`,
`run_id`, `system_pid`, `trigger`, `actor`, `cmd`, plus `state`, `exit_code`,
`duration_ms`, `error` on end events. `None` fields are omitted.

- **Run events:** `start`, `exit`, `spawn_error`, `timeout`, `skipped`,
  `restart_scheduled`, `gave_up`.
- **Audit events** (control actions, dotted names): `service.*`, `task.*`,
  `config.reload`, `pm.kill`, `pm.cleanup`, `pm.gc`.

`cmd` is redacted (`proc_events.redact_cmd`): secret-looking `KEY=value` /
`--key=value` values, the argument after a secret-looking flag and
`Bearer …` tokens are masked; arguments are capped at 32, each at 200
characters. Environment values are never written.

Read by the process statistics and the `/api/v1/stats/processes` routes
(recent events, `audit` filter, CSV export). See
[Process Management](processes.md#process-event-log-geeniiproc_eventspy).

## 3. Process and service output

| Source | Where the output goes | How to read it |
|---|---|---|
| Process manager, incl. scheduler `cmd` tasks | `processes/<run-id>/stdout.log` and `stderr.log` | `geenii pm output <run-id> [--stream stderr]` |
| Supervisor services and apps | in-memory buffer (400 lines) **and** the daemon's Python log | `geenii supervisor logs <name>`, `supervisor.logs` / `apps.logs` RPC |
| Detached server (`geenii server start --detach`) | `logs/server.log` (or `--log-file`), stdout + stderr merged | the path is printed on start and shown by `geenii server status` |
| Server/daemon started by the desktop app | `<app log dir>/server.log`, `daemon.log` | the desktop app's service log view |

Supervisor output is not persisted to its own file: after a daemon restart
it is only available in `geenii-daemon.log` (with `GEENII_LOGGING=plain`).

## Adding logging

- Use `logger = logging.getLogger(__name__)`; do not call `basicConfig` or add
  handlers in library code. Entry points call `init_logging()`.
- Do not log secrets. Use `proc_events.redact_cmd` for command lines.

## Limitations

- Only `proc-events-*` files are pruned. The daily `ai-*`, `tool-use-*` and
  agent logs, the monthly usage logs, `server.log` and the desktop app logs
  grow without limit; delete old files yourself.
- `GEENII_LOGGING=rich` writes no log file.
- There is no environment variable for the root log level.
