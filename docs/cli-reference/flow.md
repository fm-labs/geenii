# geenii flow

Run and inspect flows: step pipelines defined in a `.yaml`/`.yml`, `.json` or `.toml` file.
Flows run locally in the CLI process; they don't need the daemon (`flow run
--daemon` runs them in the daemon instead). Runs are recorded in the run store
(`~/.geenii/flow-runs/`), so they can be inspected, answered, resumed and
cancelled later, also when the daemon or the API started them.

Commands that take a flow accept a file path or the **name** of a flow in
`~/.geenii/flows` or the working directory's `.geenii/flows` (which overrides
the user's). For the
file format, the processors and how steps pass data, see the developer guide
page [Flow](../developer-guide/flow.md).

## Synopsis

```
geenii flow <command> [OPTIONS]
```

## Commands

### run

```
geenii flow run <NAME|PATH> [OPTIONS]
```

Run a flow in this process. Step events (start, end, skipped, warnings,
interactions and any events the steps yield, e.g. output lines) are printed to
**stderr** as they happen. When the flow is done, a summary is printed to
**stdout**: the status of each step, then the flow output as JSON.

When a step asks for user input (an `interaction` step, a breakpoint, a tool
approval), the question is asked on the terminal if stdin is a terminal
(`--interactive`). Otherwise (`--no-interactive`, or input from a pipe) the run
suspends: it is saved as `waiting`, the summary lists the pending interactions
with the `geenii flow answer` command to continue, and the exit code is 3.

#### Options

| Option | Short | Description |
|---|---|---|
| `--input` | `-i` | Flow input, available as `${input}` and passed to the root steps. Parsed as JSON if possible, otherwise used as a plain string. `-` reads it from stdin |
| `--var KEY=VALUE` | `-v` | Set a flow variable (`${vars.KEY}`), overriding the file's `vars`. VALUE is parsed as JSON if possible. Repeatable |
| `--env KEY=VALUE` | `-e` | Set an env var for the run, overriding the process env (for `${env.KEY}`, secrets and command steps). Repeatable |
| `--env-file FILE` | | Read env vars from a `.env` file (`KEY=VALUE` lines, `#` comments, optional `export` and quotes). Repeatable; `--env` wins |
| `--break STEP` | | Pause before STEP (asks for approval, like `pause_before`). Repeatable |
| `--max-workers` | `-w` | Number of steps that may run at the same time, overriding `max_workers` in the file |
| `--json` | | Print the run snapshot (with `--no-store`: the `FlowResult`) as JSON instead of the summary |
| `--quiet` | `-q` | Don't print step events |
| `--snapshot FILE` | `-s` | Also write a JSON snapshot of the run to FILE. See [Snapshots](../developer-guide/flow.md#snapshots) |
| `--run-id ID` | | Id of the run (also `--context-id`). Default: a generated UUID |
| `--interactive / --no-interactive` | | Ask interactions on the terminal, or suspend the run. Default: interactive if stdin is a terminal |
| `--no-store` | | Don't record the run in the run store (it can't be answered or resumed later) |
| `--daemon` | | Run the flow in the geenii daemon and follow its events. Interactions are asked on the terminal (with `--interactive`) and answered through the daemon; Ctrl-C cancels the run. Not with `--no-store` or `--snapshot`. Exit codes as without `--daemon` |
| `--processor-module MODULE` | `-m` | Import a Python module that registers custom processors or services. Repeatable |

#### Exit codes

| Code | Meaning |
|---|---|
| `0` | The flow succeeded |
| `1` | The flow failed, was aborted or cancelled, the file is invalid, or the graph is invalid (unknown step in an edge, cycle) |
| `2` | Invalid command-line usage (e.g. `--var` without `=`) |
| `3` | The run waits for an interaction (see `answer`) |

#### Examples

```bash
geenii flow run examples/flow_example.yaml
```

```bash
geenii flow run my_flow -i '{"url": "https://example.com"}' -v target=prod -e GH_TOKEN=... -w 4
```

```bash
echo "some text" | geenii flow run my_flow.yaml -i - -q --json
```

```bash
geenii flow run deploy --break publish --no-interactive
```

### validate

```
geenii flow validate <NAME|PATH> [--strict] [--json] [--processor-module MODULE ...]
```

Check a flow without running it, and print its execution order with each
step's predecessors. It checks:

- that the file can be read and has a valid structure (step fields, unique
  step ids),
- the graph: edges to unknown steps and cycles,
- that every step's processor exists (registered, or importable as
  `package.module:ClassName`),
- step and service configs against their config models; values containing
  `${...}` references are skipped, since they are only known during a run,
- services: unknown service ids in steps, unknown service types.

All problems are printed to stderr, and the command exits with code 1 if there
are any. `--json` prints them as a list of `{severity, message, step_id, path}`
instead.

It also warns about `${...}` references to a step that the referencing step
doesn't depend on (directly or indirectly through `depends_on` or edges), to the
step itself, or to an unknown name, and about undeclared env vars and secrets,
deprecated processor names, `pause_before` steps and `ask` rules in the tool
policy (the flow can't run unattended). Warnings are printed to stderr as
`warning: ...` and don't change the exit code, unless `--strict` is given: then
any warning exits with code 1. `geenii flow run` emits the reference warnings
as `run.warning` events and runs the flow anyway.

```
$ geenii flow validate examples/flow_example.yaml
Flow 'example' is valid (4 steps, max_workers=1)

Execution order:
  step0 [echo]
  step1 [http_request]  (after step0)
  step2 [execute_command]  (after step1)
  step3 [execute_script]  (after step2)
```

### graph

```
geenii flow graph <NAME|PATH> [OPTIONS]
```

Print the flow's graph (steps as nodes, labelled with id and processor; edges as
arrows) as **Mermaid** or **Graphviz DOT**, or render it to an image.

#### Options

| Option | Short | Description |
|---|---|---|
| `--format` | `-f` | `mermaid`, `dot`, `svg`, `png` or `pdf`. Default: taken from the `--output` file extension, otherwise `mermaid` |
| `--output FILE` | `-o` | Write to FILE instead of stdout. Required for image formats |
| `--direction` | `-d` | Layout direction: `LR` (left to right, default), `TB`, `RL`, `BT` |
| `--processor-module MODULE` | `-m` | As for `run` |

File extensions used when `--format` isn't given: `.mmd`, `.mermaid` and `.md`
become `mermaid`; `.dot` and `.gv` become `dot`; `.svg`, `.png` and `.pdf` are
rendered as images. Any other extension gets `mermaid`.

Image formats are rendered with Graphviz, so the `dot` command must be
installed (`brew install graphviz`, `apt install graphviz`). Without it the
command exits with code 1; the `mermaid` and `dot` text formats work anyway.
An edge to an unknown step exits with code 1. Cycles are drawn as they are.

#### Examples

```bash
geenii flow graph my_flow.yaml
```

```bash
geenii flow graph my_flow.yaml -o my_flow.svg
```

```bash
geenii flow graph my_flow.yaml -f dot | dot -Tpng -o my_flow.png
```

Mermaid output renders directly in GitHub and GitLab Markdown inside a
` ```mermaid ` block, and in the editor at <https://mermaid.live>. To turn it
into an image without Graphviz, use the Mermaid CLI:
`npx @mermaid-js/mermaid-cli -i flow.mmd -o flow.svg`.

```
$ geenii flow graph examples/flow_example.yaml
flowchart LR
    n0["step0<br/>(echo)"]
    n1["step1<br/>(http_request)"]
    n2["step2<br/>(execute_command)"]
    n3["step3<br/>(execute_script)"]
    n0 --> n1
    n1 --> n2
    n2 --> n3
```

### list

```
geenii flow list [--json]
```

List the flows found in `~/.geenii/flows` and the working directory's
`.geenii/flows`, with their file paths. A name in both directories is listed
once, with the working directory's file. If there are none, it prints the
directories it looked in. `--json` prints a list of `{"name", "filepath", "source"}`.

### processors

```
geenii flow processors [--json] [--processor-module MODULE ...]
```

List the registered processor types (the values a step's `processor` field
can take) with the first line of their docstring. Use `-m` to include custom
processors from your own modules. `--json` prints each type's name, title,
description, category, icon, deprecated aliases and the JSON schemas of its
config and output.

```
$ geenii flow processors
echo                 Returns the configured message, or the step input if no message is set
execute_command      Runs a command in a subprocess. The flow's env is merged under the step's `env`.
execute_pm_command   Starts a background process via the geenii daemon's process manager, optionally waiting for it
execute_script       Runs a Python script in a separate interpreter process.
http_request         Sends an HTTP request. `body` is sent as JSON, `form` form-encoded, `content` as is; a JSON response is parsed into `data`.
interaction          Asks the user (a breakpoint): approve, choose, enter a value or fill a form.
read_file            Reads a text file. JSON, TOML or lines are parsed into `data`; format "auto" picks by file extension.
service_call         Calls a method of a service (only methods the service marks as callable). The output is the method's result.
```

### services

```
geenii flow services [--json] [--processor-module MODULE ...]
```

List the service types and the shared service definitions in
`~/.geenii/services` and the working directory's `.geenii/services`. `--json`
prints `{"types": [...], "definitions": [...]}`; a type has its description,
config schema and callable methods.

## Run commands

These work on the runs in the run store: runs of `geenii flow run` without
`--no-store`, and later runs started through the API.

### runs

```
geenii flow runs [--flow NAME] [--status STATUS ...] [--limit N] [--json]
```

List runs, newest first: id, flow, status, start time and duration.
`--status waiting` lists the runs that wait for an answer.

### show

```
geenii flow show <RUN_ID> [--json]
```

The run's status, its steps (status, duration, error or skip cause), pending
interactions and output. `--json` prints the whole snapshot (`run.json`).

### trace

```
geenii flow trace <RUN_ID> [--width N]
```

A timeline built from the run's event log: one bar per step attempt with its
duration and status, then the run's milestones, interactions and warnings with
their time offsets.

```
$ geenii flow trace r1
Run r1: 1.975s

  a     #1 |█                                       |    0.000s  success
  ok    #1 |█                                       |    0.000s  waiting  ok:answer
  ok    #2 |                                       █|    0.000s  success
  b     #1 |                                       █|    0.000s  success

     0.000s  started
     0.011s  [ok] asks ok:answer: Continue?
     0.012s  waiting
     1.954s  [ok] answered ok:answer
     1.956s  resumed
     1.975s  finished (success)
```

### logs

```
geenii flow logs <RUN_ID> [--follow] [--after SEQ] [--json]
```

Print the run's events with their sequence numbers. `--follow` (`-f`) keeps
printing new events until the run finishes or waits. `--after` starts after a
sequence number; `--json` prints the raw NDJSON lines.

### answer

```
geenii flow answer <RUN_ID> <INTERACTION_ID> <VALUE> [--no-resume] [--interactive/--no-interactive] [-q] [--json]
```

Answer an interaction of a waiting run and resume the run in this process
(once no interaction is pending). VALUE is parsed as JSON if possible; `yes`
and `no` work for approvals. An invalid answer exits with code 1. The exit
codes after resuming are those of `run`.

### resume

```
geenii flow resume <RUN_ID> [--force] [--keep-failed] [--interactive/--no-interactive] [-q] [--json]
```

Continue a waiting, failed or cancelled run in this process. Successful steps
keep their results; failed, skipped and pending steps run again (failed ones
not with `--keep-failed`). The flow is reloaded from its file if it still
exists; if the file changed since the run started, resuming is refused unless
`--force`. A run started with `--env` gets the same env again (secret values
excepted; they are read from the process env).

### cancel

```
geenii flow cancel <RUN_ID>
```

Cancel a run. A waiting run is marked cancelled. A run executing in another
process gets a cancel request and stops within about a second (running
commands are killed).

### purge

```
geenii flow purge [--older-than DURATION]
```

Delete finished runs (success, failed, aborted, cancelled) that ended before
DURATION ago (`3d`, `12h`, `30m`; a plain number is days). Without
`--older-than`, the retention setting `flow.run_retention_days` in the user
settings is used (default 7 days; 0 keeps all runs). Waiting runs are never
deleted. The daemon also purges on start and once a day.

### runner

```
geenii flow runner [--reload] [--json]
```

Show the daemon's flow runner: active and queued runs, the concurrency limit
(`flow.max_concurrent_runs` in the user settings, default 4), the cron and
watch [triggers](../developer-guide/flow.md#triggers) it watches with their
next run, and its flow dirs. `--reload` adds the working directory's
`.geenii/flows` to the daemon's flow dirs and rescans the triggers (the daemon
rescans by itself every minute). Needs a running daemon.
