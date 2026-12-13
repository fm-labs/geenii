# Flow: Step Pipelines

`geenii/flow/` runs steps as a directed acyclic graph (DAG). The steps are the
nodes, and **edges** (`from_step -> to_step`) define the order. A step's output
becomes the input of the steps after it, and a step's config can reference the
results of any step that ran before it. Flows are defined in Python or loaded
from a YAML, JSON or TOML file.

Two terms:

- A **step** is a node in the flow, defined by a `FlowStepSpec`: its id, its
  config, its edges and what happens when it fails.
- A **processor** is the class that handles a step: a `FlowProcessor`
  subclass, picked by the spec's `processor` field (e.g. `"echo"`). One
  processor type can handle many steps, and a new processor instance is
  created each time a step runs.

| Module | Contents |
|---|---|
| `geenii/flow/flow.py` | `Flow`, `FlowDefinition`, `FlowStepSpec`, `FlowProcessor`, `FlowContext`/`StepContext`, results, snapshots, processor registry |
| `geenii/flow/events.py` | `FlowEvent` (what a run emits) and `StepEvent` (what processors yield) |
| `geenii/flow/secrets.py` | Env and secret declarations, `SecretProvider`, redaction |
| `geenii/flow/service/` | Services: `FlowService` base and registry (`base.py`), built-in `http`, `github`, `smtp`, `mcp` |
| `geenii/flow/interaction.py` | `Interaction` and answer validation |
| `geenii/flow/policy.py` | Tool approval policy and `FlowPolicyHitlController` |
| `geenii/flow/expr.py` | The condition language of `when:` |
| `geenii/flow/triggers.py` | `TriggerSpec`: cron, webhook and file watch triggers |
| `geenii/flow/store.py` | `RunStore`: persistent runs (`run.json` + `events.ndjson`) |
| `geenii/flow/runner.py` | `FlowRunner`: persistent runs, background runs, cancel, answer, resume |
| `geenii/flow/daemon.py` | `FlowRunnerService`: runs flows in the daemon (API runs, queue, triggers, purge) |
| `geenii/flow/processor/` | Built-in processors: `agent`, `echo`, `execute_command`, `execute_pm_command`, `execute_script`, `flow`, `http_request`, `interaction`, `llm`, `mcp_resource`, `mcp_tool`, `read_file`, `service_call`, `tool`, `transform`, `write_file` |
| `geenii/server/flow_routes.py` | HTTP API: configure and run flows (see [HTTP API](#http-api)) |
| `geenii/flows.py` | `FlowRegistry` and `FlowSpec`: the flow files found in the flow directories (see [Flow directories](#flow-directories)) |

A runnable example is in `src/xflow.py` (`uv run python src/xflow.py`), and
file-based ones are in `examples/flow_example.yaml` and
`examples/pm_flow_example.yaml` (runs steps through the daemon's process
manager; see [`execute_pm_command`](#execute_pm_command)).

`run()` is **synchronous**: it returns when the flow is done. By default steps
run one at a time in the calling thread; with `max_workers > 1`, independent
steps run in parallel in a thread pool (see
[Parallel execution](#parallel-execution)). `geenii flow run` runs the flow in
the CLI process; runs started through the HTTP API, by
[triggers](#triggers) or with `geenii flow run --daemon` run in the daemon
(see [Running in the daemon](#running-in-the-daemon)).

`FlowRunner` (`geenii/flow/runner.py`) adds persistence on top of `run()`:
runs are recorded in a per-user `RunStore`, can run in a background thread, be
cancelled, wait for user interactions and be resumed. See
[Run store and runner](#run-store-and-runner).

From the command line, use [`geenii flow`](../cli-reference/flow.md):
`geenii flow run NAME|FILE`, `geenii flow validate`, `geenii flow graph`,
`geenii flow list`, `geenii flow processors`, `geenii flow services`, the run
commands `runs`, `show`, `trace`, `logs`, `answer`, `resume`, `cancel`, `purge`,
and `geenii flow runner` (the daemon's flow runner and its triggers).

---

## Quick start

```python
import sys
from geenii.flow import Flow, FlowStepSpec

flow = Flow(
    name="demo",
    variables={"greeting": "hello"},
    steps=[
        FlowStepSpec(id="greet", processor="echo", config={"message": "${vars.greeting}"}),
        FlowStepSpec(
            id="upper",
            processor="execute_command",
            depends_on="greet",
            config={
                "command": [
                    sys.executable,
                    "-c",
                    "import sys; print(sys.argv[1].upper())",
                    "${greet.message}",
                ]
            },
        ),
    ],
)

result = flow.run()
print(result.status)  # "success"
print(result.get("upper").output)  # {"stdout": "HELLO\n", "stderr": "", "rc": 0}
print(result.output)  # output of the last successful step
```

Steps can also be given as plain dicts (`{"id": ..., "processor": ..., "config": ...}`)
or added later with `flow.add_step(...)`.

---

## Step specs

Each entry in a flow is a `FlowStepSpec`:

| Field | Type | Default | Meaning |
|---|---|---|---|
| `id` | `str` | required | Unique id within the flow; used in references and results |
| `processor` | `str` | required | The processor that handles the step: a registered name (`"echo"`) or `"package.module:ClassName"` |
| `config` | `dict` | `{}` | Settings passed to the processor; string values may contain `${...}` references |
| `on_error` | `"stop"` \| `"continue"` | `"stop"` | What happens when this step fails |
| `depends_on` | `list[str]` (or one `str`) | `[]` | Ids of steps this step depends on (runs after); each adds an edge |
| `name`, `description` | `str` | | For UIs |
| `timeout` | seconds | | Cancel the step after this long (it fails with a `TimeoutError`) |
| `pause_before` | `bool` | `false` | Ask for approval before the step runs (a breakpoint) |
| `when` | condition | | Run the step only if this is true; see [Conditions, retries and loops](#conditions-retries-and-loops) |
| `retry` | `{attempts, delay, backoff, max_delay}` or a number | | Run a failed step again |
| `foreach` | list or `${...}` | | Run the step once per item; its output is the list of outputs |

Step ids must be unique and cannot be `input`, `vars`, `env`, `secrets`,
`services` or `foreach` (these are reserved for references). Both rules are checked when the step is added, and violations
raise `FlowError`.

---

## Edges and execution order

An edge `FlowEdge(from_step="a", to_step="b")` means "`b` runs after `a`, and
gets `a`'s output". There are two ways to add edges, and they can be mixed:

```python
from geenii.flow import Flow, FlowStepSpec

# explicit edges
flow = Flow("t", steps=[...], edges=[("a", "b"), {"from_step": "b", "to_step": "c"}])
flow.add_edge("c", "d")  # also: add_edge(("c", "d")), add_edge(FlowEdge(...))

# inferred from `depends_on`
flow.add_step(FlowStepSpec(id="report", processor="echo", depends_on=["left", "right"]))
```

`flow.edges` returns all edges: the explicit ones, then the ones inferred from
`depends_on`. Duplicate edges are ignored.

**Steps are never wired automatically.** A step without edges is an
independent root: it gets the flow input and may run in parallel with other
steps. To pass a step's output on, or to make sure a step has finished before
another one references its results with `${...}`, set `depends_on` (or add an
edge).

Order rules:

- A step is **ready** once all the steps it runs after have finished
  (succeeded, or failed with `on_error="continue"`).
- With the default `max_workers=1`, steps run one at a time in topological
  order (`flow.execution_order()`). When several steps are ready, they run in
  the order they were added.
- With `max_workers > 1`, ready steps start right away, up to `max_workers`
  at a time (see [Parallel execution](#parallel-execution)).
- A step that lists itself (`add_edge("a", "a")`) raises `FlowError` right away.
- An edge to an unknown step id, or a cycle, makes `run()` (and
  `execution_order()`) raise `FlowError` before any step runs. These are the
  only errors `run()` raises.

Example: a fan-out and a join (from `src/xflow.py`):

```
greet -> upper -> count -+-> stats -+-> summary
                         +-> http  -+
```

### Drawing the graph

`flow.to_mermaid()` and `flow.to_dot()` return the graph as Mermaid flowchart
or Graphviz DOT text. Nodes are labelled with the step id and processor, and
`flow.edges` become the arrows. Both take a layout direction (`"LR"` by default, or `"TB"`, `"RL"`,
`"BT"`). They raise `FlowError` for an edge to an unknown step; cycles are
drawn as they are.

```python
print(flow.to_mermaid())
# flowchart LR
#     n0["greet<br/>(echo)"]
#     n1["upper<br/>(execute_command)"]
#     n0 --> n1
```

Mermaid node ids are generated (`n0`, `n1`, ...) in step order, so any step
id is safe to use. To render an image from the command line, use
[`geenii flow graph`](../cli-reference/flow.md#graph).

---

## Parallel execution

Set `max_workers` to let independent steps run at the same time:

```python
flow = Flow("t", steps=[...], max_workers=4)  # default for this flow
result = flow.run()
result = flow.run(max_workers=1)  # override for one run
```

In a flow file, set `max_workers = 4` at the top level. Values below 1 make
`run()` raise `FlowError`.

How it works:

- `max_workers=1` (the default) runs every step in the calling thread, exactly
  as before.
- With `max_workers > 1`, steps run in a `ThreadPoolExecutor`, in threads
  named `flow-<flow name>_N`. The runner thread starts every ready step (in
  insertion order) while fewer than `max_workers` are running, and starts
  more steps as running ones finish.
- Threads suit the built-in processors, which mostly wait on subprocesses and
  HTTP. CPU-heavy Python code in a processor doesn't run in parallel because of
  the GIL; use `execute_script` to run it in its own process.
- `FlowResult.steps` is always in execution order, not completion order, so
  results look the same whichever thread finished first.

Failures and aborts while steps run in parallel:

- When a step fails with `on_error="stop"` or aborts, no new steps start.
  Steps that are **already running keep running to the end**, and their
  results are recorded as usual. The steps that never started are marked
  `"skipped"`.
- A running step can check `ctx.stopping` (it becomes `True` once the flow is
  stopping) to finish early. There is no way to kill a running step from the
  outside.
- If an aborted step and a failed step both happen in one run, the flow
  status is `"aborted"`.

Thread safety for processor authors:

- `on_event` callbacks are called one at a time (under a lock), so a
  callback doesn't have to be thread-safe. A slow callback slows down every
  step that emits events.
- `ctx.results` is only written by the runner thread, after a step finishes.
- `ctx.vars` is shared between steps. Changing it from a processor isn't
  synchronized.

---

## Data between steps

There are two ways data moves through a flow:

1. **Input from predecessors.** The `input_data` that a step's processor
   receives in `process()` depends on how many steps it runs after:

   | Predecessors | `input_data` |
   |---|---|
   | none (a root) | the value passed to `flow.run(input_data=...)` |
   | one | that step's output |
   | several | `{step_id: output, ...}`, in edge order |

   A predecessor that failed with `on_error="continue"` contributes `None`.
2. **References in config.** Before a step's processor is created, the step's
   `config` is resolved against the run state.

### Reference syntax

| Reference | Resolves to |
|---|---|
| `${input}` | The value passed to `flow.run(input_data=...)` |
| `${vars.name}` | A flow variable (`Flow(variables=...)` or `[vars]` in a file) |
| `${step0}` | The whole output of step `step0` |
| `${step0.stdout}` | A field of that output |
| `${step0.items.0.name}` | Paths go through dict keys, list indexes and attributes |
| `${env.NAME}`, `${secrets.NAME}`, `${services.id.key}` | See [Env, secrets and services](#env-secrets-and-services) |
| `${foreach.item}`, `${foreach.index}`, `${foreach.count}` | In a step with `foreach:`: the current item, its index and the number of items |
| `$${...}` | A literal `${...}` |

Resolution rules:

- A string that is **exactly one reference** gets the raw value, keeping its
  type: `"${a.items}"` becomes a list.
- A string with **other text around a reference** is interpolated as text.
  Strings are inserted as they are, and other values are inserted as JSON.
- References are resolved inside nested dicts and lists.
- A reference to an unknown step or a missing field fails the step with a
  `FlowError`.
- Only steps that have already succeeded can be referenced. Outputs are
  stored as plain data, so pydantic outputs are dumped to dicts.
- References don't add edges. A step that references `${a.x}` must depend on
  `a` (directly or indirectly); otherwise whether `a` has run yet depends on
  insertion order and `max_workers`.

`flow.check_references()` checks this without running the flow. It returns a
warning for each reference to a step that the referencing step doesn't depend
on, to the step itself, or to an unknown name. `${input}`, `${vars...}` and
`$${...}` escapes are not checked. `run()` logs these warnings on the
`geenii.flow.flow` logger and then runs the flow anyway, and
`geenii flow validate` prints them. `flow.ancestors()` returns, for each step,
the ids of all steps it depends on directly or indirectly.

> **Shell commands:** with `execute_command` and `shell: true`, interpolated
> values are pasted into the command line as text. A trailing newline (common
> in `stdout`) splits the command, and an untrusted value can inject shell
> syntax. Prefer a list `command` with `shell: false` and pass values as
> separate arguments.

---

## Conditions, retries and loops

```yaml
steps:
  - id: build
    processor: execute_command
    config: {command: [make, build]}
    on_error: continue
    retry: {attempts: 3, delay: 2, backoff: 2}   # or just `retry: 3`
  - id: notify
    processor: http_request
    depends_on: build
    when: ${build.returncode} != 0 and not ${vars.quiet}
    config: {url: "https://hooks.example.com", method: POST, body: {failed: true}}
  - id: thumbnails
    processor: execute_command
    depends_on: build
    foreach: ${build.stdout_lines}
    config: {command: [convert, "${foreach.item}", "-resize", "200", "thumb-${foreach.index}.png"]}
```

**`when:`** is a condition, evaluated when the step is ready (all its
predecessors passed). If it is false, the step is skipped with the cause
`when: false`, and it **counts as finished** for its dependents (they run; its
output is `None`). A condition that can't be evaluated (an unknown reference,
comparing a string with a number using `<`) fails the step.

Conditions are a small, safe language (`geenii/flow/expr.py`), parsed but
never passed to `eval`:

- `${...}` references, literals (numbers, `'...'`/`"..."`, `true`/`false`/`null`, lists),
- `and`, `or`, `not`, `==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in`, unary `-`, parentheses, chained comparisons (`0 < ${x} <= 10`),
- a single reference or value is tested for truthiness (`when: ${confirm}`, `when: false`).

Function calls, attributes, indexing and arithmetic are not allowed;
`flow validate` reports them.

**`retry:`** runs a failed step again: `attempts` in total (default 3), waiting
`delay` seconds (default 1) before the first retry, multiplied by `backoff`
(default 1) after each one, at most `max_delay`. Each retry emits `step.retry`
(`attempt`, `of`, `error`, `delay`) and runs with the next attempt number
(`ctx.attempt`). Timeouts apply per attempt. Skipped (breakpoint), cancelled,
aborted and waiting steps are not retried, and a run that stops ends the
retries.

**`foreach:`** runs the step once per item of a list (a `${...}` reference or
a literal list; a dict gives `{key, value}` items). The config is resolved per
item with `${foreach.item}`, `${foreach.index}` and `${foreach.count}`. Items
run one after the other, each with a `step.progress` event (`index`, `count`).
The output is the list of the item outputs; the first failing item fails the
step (`item <n>: <error>`). Interactions of an item have the id
`<step>[<index>]:<key>`, so each item asks separately.

---

## Sub-flows

The `flow` processor runs another flow:

```yaml
- id: deploy_eu
  processor: flow
  config:
    flow: deploy                # a flow name, or a file path (relative to this flow's file)
    input: {region: eu}         # default: the step input
    vars: {dry_run: false}
    env: {AWS_PROFILE: eu}
```

The output is the sub-flow's output; a failed or cancelled sub-flow fails the
step. With a run store (`FlowRunner`, the daemon, `geenii flow run`), the
sub-flow is its own run with the id `<run id>.<step id>` and
`parent_run_id` set (`GET /flow-runs?parent=<run id>`). A resumed parent
continues a sub-flow that didn't finish instead of starting it again.

Interactions of the sub-flow are asked through the parent step, with the id
`<step>:<sub-flow interaction id>` (e.g. `deploy_eu:approve:answer`). Without
a live responder both runs wait; answering the parent's interaction resumes
the parent, which resumes the sub-flow. A tool approval asked inside a
sub-flow (an `ask` rule during an agent turn) can only be answered by a live
responder; otherwise it is denied. Sub-flows can nest 8 levels deep.

---

## Running and results

```python
result = flow.run(input_data=None, on_event=None)
```

`run()` executes the steps in execution order and returns a `FlowResult`.
Exceptions raised by a processor are caught and recorded; they don't propagate out
of `run()`. An invalid graph raises `FlowError` before any step runs (see
[Edges and execution order](#edges-and-execution-order)).

Each run has a **context id**, `FlowContext.id`. By default it is a random
UUID (32 hex characters), generated for every run. Pass
`run(context_id="...")` to use your own, e.g. to match a run with a job in
another system. Processors can read it as `ctx.id`.

Other `run()` arguments: `env` (overrides of the process env, see
[Env, secrets and services](#env-secrets-and-services)), `responder` and
`breakpoints` (see [Interactions and breakpoints](#interactions-and-breakpoints)),
`resume`/`answers` (continue a run from a snapshot), and `on_start` (gets the
`FlowContext` before the first step, e.g. to call `ctx.cancel()` from another
thread).

`FlowResult`:

| Member | Meaning |
|---|---|
| `name` | Flow name |
| `context_id` | Context id of the run |
| `status` | `"success"`, `"failed"` (any step failed), `"aborted"`, `"cancelled"`, or `"waiting"` (an interaction needs an answer) |
| `steps` | `list[StepResult]`, one per step in the flow, in execution order |
| `output` | The flow's `output:` value (resolved when the run succeeded); without it, the output of the single leaf step, or `{leaf_id: output}` when the flow has several leaves |
| `error` | A run-level error, e.g. an input that doesn't match `inputs:` |
| `interactions` | Pending interactions of a waiting run |
| `get(step_id)` | The `StepResult` for a step, or `None` |

A leaf is a step no other step runs after. Leaves that didn't succeed are left
out of the `{leaf_id: output}` dict.

`StepResult` has `step_id`, `status` (`"success"`, `"failed"`, `"aborted"`,
`"skipped"`, `"cancelled"`, `"waiting"`, or `"pending"` for steps of a waiting run
that haven't run yet), `output`, `error` (`"ExceptionType: message"`), `duration`
in seconds, `attempt`, `started_at`/`finished_at`, `cause` (why it was skipped)
and `waiting_for` (the interaction id of a waiting step).

### Errors and aborting

- `on_error="stop"` (the default): the flow status becomes `"failed"` and the
  steps that depend on the failed step (directly or indirectly) are marked
  `"skipped"`, with a `cause` like `'build' failed`. Independent branches keep
  running.
- `fail_fast: true` (flow level) restores stopping the whole flow: after the
  first failure no new steps start, and the remaining ones are skipped (`run
  stopped`). Steps that are already running finish first; long-running ones see
  `ctx.stopping`.
- `on_error="continue"`: the step is marked `"failed"` and the flow continues.
  Steps after it still run and get `None` for its output. The final flow
  status is still `"failed"`.
- A processor can call `ctx.abort("reason")` to end the flow. The step is marked
  `"aborted"` with the reason as its error, the remaining steps are skipped,
  and the flow status is `"aborted"`.
- A step `timeout` (seconds) cancels the step: its `ctx.stopping` turns true,
  `execute_command`/`execute_script` kill their process, and a generator
  processor is stopped at its next event. The step fails with a `TimeoutError`.
  A processor that blocks without yielding events or checking `ctx.stopping`
  can't be interrupted.
- `ctx.cancel(reason)` (from any thread, e.g. via `on_start`) cancels the run:
  no new steps start, running steps are stopped as for a timeout and end as
  `"cancelled"`, the others are skipped, and the flow status is `"cancelled"`.

### Events

Pass `on_event` to observe a run. It is called with a `FlowEvent`, one at a
time, also with parallel steps:

| Field | Meaning |
|---|---|
| `seq` | Sequence number within the run, starting at 1; a resumed run continues the numbering |
| `ts` | UTC timestamp |
| `run_id` | The context id |
| `type` | See below |
| `step_id`, `attempt` | For step events: the step and its attempt (a step that runs again after a resume has attempt 2) |
| `parent_run_id` | For sub-flows: the run of the parent flow |
| `data` | Depends on the type; secret values are masked as `***` |

Event types are the contract between the engine, routes and UIs:

| Type | `data` |
|---|---|
| `run.queued` | `flow`, `position`: the daemon queued the run (too many active runs) |
| `run.started` | `flow`, `flow_version`, `input`, `breakpoints`, `trigger` (what started the run, e.g. `{"type": "cron", "id": "nightly"}`) |
| `run.resumed` | `reason` (e.g. `{"interaction": id}`), `kept` (step ids whose results were kept), `rerun` |
| `run.warning` | `message`: an unset or undeclared env var or secret, a reference to a step the step doesn't depend on, a deprecated processor name, a tool call nobody could approve |
| `step.started` | `processor`, `name`, `config`: the config as resolved (secrets masked, long strings truncated; `${services...}` references are shown unresolved) |
| `step.<type>` | What a processor yields: a `StepEvent("log", ...)` becomes `step.log`. Built-in types: `step.log`, `step.stdout`, `step.stderr`, `step.data` (yielded values that aren't `StepEvent`s; agent messages), `step.progress` (foreach items), `step.tool_call` (`tool`, `arguments`, `decision`, `approved`), `step.llm` (`model`, `usage`, `duration` or `calls`), `step.subflow` (`run_id`, `flow`, then `status`) |
| `step.retry` | `attempt` (the next one), `of`, `error`, `delay` |
| `step.finished` | `status`, `error`, `duration`, `started_at`, `finished_at`; `cause` (skipped at a breakpoint), `waiting_for`, and `traceback` for an exception |
| `step.skipped` | `cause`: `'<step>' failed`, `'<step>' skipped`, `when: false` (with `when`), `run stopped`, `run cancelled`, or an input error |
| `interaction.requested` | The `Interaction` |
| `interaction.answered` | `id`, `answer` (`***` for secret interactions) |
| `run.waiting` | `interactions`: the pending ones. Last event until the run is resumed |
| `run.finished` | `status`, `output`, `error`, `cancel_reason`. Last event of the run |

Events are also logged at debug level on the `geenii.flow.flow.<flow name>`
logger. Processors still yield `StepEvent(type, data)`; the engine wraps them.

---

## Env, secrets and services

### Env

```yaml
env:
  GH_OWNER: fmlabs     # default; the process env overrides it
  GH_TOKEN: null       # from the process env, no default
```

`${env.NAME}` resolves to the process env value if set, otherwise the flow's
default. The process env is the env of the process running the flow (the CLI,
later the daemon) plus the run's overrides: `run(env={...})`, or
`geenii flow run --env K=V --env-file .env`. **Only declared names resolve**,
so a downloaded flow can't read arbitrary env vars: an undeclared name, and a
declared name without a value, resolve to `""` and emit a `run.warning`.
`flow validate` warns about undeclared references. `${env}` alone is a dict of
the declared names that have a value.

`execute_command`, `execute_script` and `execute_pm_command` get the declared
env vars merged under their step's own `env`.

### Secrets

```yaml
secrets:
  GH_TOKEN: {}                    # read from the GH_TOKEN env var (also: `GH_TOKEN:` with no value)
  SMTP_PASSWORD: {name: MAIL_PW}  # read from the MAIL_PW env var
```

`${secrets.NAME}` resolves like env, through a `SecretProvider` chosen by the
`from:` key (default and, for now, only `env`). Processors and services get the
real value. Each resolved value is registered with the run's `Redactor`, which
masks it as `***` in events, snapshots, step errors and the run store.
Secret values are never stored; a resumed run resolves them again. More
providers (encrypted file, Vault) can be added with
`register_secret_provider(kind, provider)` without changing flow files beyond
`from:`. Values shorter than 4 characters aren't masked.

### Services

A service is a configured object that steps share during a run, such as an
API client. Service types are registered like processors (`@register_service`),
one module per type in `geenii/flow/service/`. A flow declares instances under
`services:` (a mapping of id to definition):

```yaml
secrets:
  GH_TOKEN: {}

services:
  github:
    type: github
    config:
      owner: fmlabs
      token: ${secrets.GH_TOKEN}

steps:
  - id: issue
    processor: service_call
    config:
      service: github
      method: create_issue
      args: {title: "Release ${vars.version}", repo: geenii}
  - id: show
    processor: echo
    config:
      message: ${services.github.owner}
```

- **Lifecycle:** a service is created and opened on first use in a run
  (`open()`), and closed when the run ends, fails or suspends (`close()`). Its
  config is resolved in the run's context, so it can use `${env.*}`,
  `${secrets.*}` and `${vars.*}`.
- **Use from processors:** `ctx.service("github", GithubService)` returns the
  opened instance and checks its type. The `service_call` processor calls a
  method that the service marks with `@service_method`; other methods can't be
  called from flow files.
- **Values:** `${services.<id>.<key>}` reads from the service's `values()`.
- **Thread safety:** a service with `thread_safe = False` (e.g. `smtp`) is
  never used by two steps at once; the engine serializes the steps whose config
  names it (`service: <id>` or `${services.<id>...}`).
- **Shared definitions:** `~/.geenii/services/<id>.yaml` (user) and
  `./.geenii/services/<id>.yaml` (project, overrides the user's) define service
  instances for all flows. The id is the file name. A flow uses them by id
  without declaring them (`service: github` in a step config), or overrides
  config keys with `services: {github: {config: {owner: other}}}`. A shared
  definition declares the env vars and secrets its config uses itself:

  ```yaml
  # ~/.geenii/services/github.yaml
  type: github
  config:
    owner: fmlabs
    token: ${secrets.GH_TOKEN}
  secrets:
    GH_TOKEN: {}
  ```

Built-in service types:

| Type | Config | Callable methods |
|---|---|---|
| `http` | `base_url`, `headers`, `bearer_token`, `username`/`password` (basic auth), `timeout`, `verify` | `request(method, path, params, json, data, headers, raise_for_status)`, `get(path, params)`, `post(path, json)`; each returns `{status, headers, text, data}` |
| `github` | `token`, `owner`, `repo`, `api_url`, `timeout` | `request`, `get_repo(repo)`, `create_issue(title, body, labels, repo)`, `create_release(tag, name, body, draft, prerelease, repo)`, `list_releases(repo)`. `repo` is `name` (with the configured owner) or `owner/name` |
| `smtp` | `host`, `port` (587), `username`, `password`, `starttls`, `ssl`, `sender`, `timeout` | `send(to, subject, body, html, sender, cc, bcc)` |
| `mcp` | `server` (a server of the geenii MCP config) or `inline` (a server config: `command`/`args`/`env` or `url`) | `list_tools()`, `call_tool(tool, arguments)` → `{content, structured, is_error}`, `list_resources()`, `read_resource(uri)` → `{uri, text}` or `{uri, base64}`. Each run gets its own connection, closed when the run ends |

Writing a service:

```python
import pydantic
from geenii.flow import FlowService, register_service, service_method


class WeatherConfig(pydantic.BaseModel):
    api_key: str


@register_service("weather")
class WeatherService(FlowService):
    """Weather API"""

    config_model = WeatherConfig

    def open(self):
        self.client = make_client(self.config.api_key)

    def close(self):
        self.client.close()

    def values(self) -> dict:
        return {"units": "metric"}  # ${services.<id>.units}; no secrets here

    @service_method
    def forecast(self, city: str) -> dict:
        """Forecast for a city"""
        return self.client.get(city)
```

`FlowService.describe_type()` returns the type's docs, config schema and
callable methods (used by `geenii flow services --json` and later the routes).

---

## Interactions and breakpoints

A step can ask the user something with `ctx.interact(...)`:

```python
answer = ctx.interact(kind="approve", prompt="Publish foo.tar?")   # id "<step_id>:answer"
name = ctx.interact(Interaction(id="name", kind="input", prompt="Name?", schema={"type": "string"}))
```

`Interaction` fields: `id` (an id without `:` is prefixed with the step id;
ids must be deterministic), `kind` (`approve`, `choice`, `input`, `form`),
`prompt`, `choices`, `schema` (JSON schema for `input`/`form`), `default`,
`timeout`, `secret`, and for tool approvals `tool` (`{name, arguments}` of the
call, so a UI can show the call without parsing the prompt).

`ctx.interact()` returns, in this order:

1. a stored answer for that id (a resumed run replays its answers);
2. the answer of the run's **live responder** (`run(responder=...)`: the CLI's
   terminal prompt, or a stub in tests);
3. with `block=True` in a runner that delivers answers live
   (`FlowRunner(live_answers=True)`): the answer given with
   `FlowRunner.answer()` while the step waits, or the `default` after
   `timeout` seconds;
4. otherwise it raises `FlowSuspended`: the step ends as `"waiting"`, no new
   steps start (running ones finish), and the run ends with status `"waiting"`
   and a `run.waiting` event.

Answers are validated (`InvalidAnswer`): approvals accept booleans and
yes/no words, choices must be one of `choices`, and `input`/`form` answers must
match `schema`. The answer of a `secret` interaction is masked in events and
not stored in the snapshot.

**A suspended step runs again from the start when the run resumes.** Side
effects before `ctx.interact()` happen twice, so ask first and act after.

### The `interaction` processor and breakpoints

```yaml
- id: confirm
  processor: interaction
  depends_on: [build]
  config:
    kind: approve
    prompt: "Deploy ${build.version}?"
    on_reject: "false"   # default "fail": a "no" fails the step
```

Its output is the answer. A step with `pause_before: true`, and the steps
given as `run(breakpoints=[...])` / `geenii flow run --break STEP`, ask
`"Run step '<id>'?"` (interaction `<step_id>:pause`) before they run. A "no"
skips the step (`cause: rejected at breakpoint`) and its descendants.

## Tool policy

Tools called by `agent`, `tool` and `mcp_tool` steps are approved by a
workflow policy, so a flow normally runs without asking anything:

```yaml
policy:
  tools:
    allow: [read_file, "mcp:fs/*"]     # run without asking
    ask:   ["mcp:github/create_*"]     # needs approval (an interaction)
    deny:  ["*"]                       # refused
```

Rules match tool names by glob. Precedence is `deny` > `ask` > `allow`, and an
unmatched tool is denied. A step may narrow the policy with its own (the
`policy` key of the `agent`, `tool` and `mcp_tool` configs), never widen it:
the stricter decision of both wins (`policy.decide(tool, flow_policy,
step_policy)`).

MCP tools are named `mcp:<server>/<tool>`; rules also match the agent tool
registry's name `mcp__<server>__<tool>`, so `mcp:fs/*` covers both.

Without any policy, the steps differ: a `tool` or `mcp_tool` step names its
tool itself, so the call is allowed (the flow author chose it); an `agent`
chooses its tools, so all its tool calls are denied, with a `run.warning`.
`tool` and `mcp_tool` take `approve: true` to ask even if the policy allows
the call. Their approval is a normal interaction (`<step>:tool`): asked before
the call, so the run can suspend and the step runs again on resume.

`FlowPolicyHitlController(ctx, *policies)` is a `HumanInTheLoopController` for
processors that run agents. A denied call goes back to the agent as a refusal;
the step doesn't fail. An `ask` call asks through `ctx.interact(...,
block=True)`: the CLI's terminal responder asks right away; in a runner with
live answers the step waits for `FlowRunner.answer()` (interaction
`<step_id>:tool:<call_id>`, default timeout 300 s). The run never suspends in
the middle of an agent turn, since a replayed LLM turn wouldn't make the same
calls: if nobody can answer, the call is denied with a `run.warning`. Each
decision is emitted as a `step.tool_call` event. `flow validate` warns about
`ask` rules (`--strict` makes it an error) so unattended flows can be checked.

---

## Run store and runner

`FlowRunner(store)` runs flows and records them in a `RunStore`:

```
<geenii home>/flow-runs/<user>/<run_id>/
  run.json        FlowSnapshot, updated while the run runs
  events.ndjson   FlowEvent log, one JSON object per line
```

The geenii home is `GEENII_HOME` or `~/.geenii`. The user defaults to
`user@localhost`, the user of the server's (stub) authentication, so CLI runs
show up in the API later. Only one process writes a run; readers tail the
files.

```python
from geenii.flow.runner import FlowRunner
from geenii.flow.store import RunStore

store = RunStore()
runner = FlowRunner(store)
run_id = runner.start(flow, input_data, env={...}, breakpoints=["deploy"])
store.get(run_id).status                 # "waiting"
runner.answer(run_id, "deploy:pause", True)   # stores the answer and resumes the run
```

| Method | Does |
|---|---|
| `start(flow, input, *, variables, env, breakpoints, run_id, background)` | Starts a run. In the foreground it returns when the run ended or suspended; with `background=True` it returns once the run is in the store |
| `answer(run_id, interaction_id, answer, *, resume=True)` | Delivers the answer to a step of an active run that waits for it (`"delivered"`), or stores it for a waiting run and resumes the run once no interaction is pending (`"resumed"` / `"stored"`) |
| `resume(run_id, *, flow, force, rerun_failed)` | Continues a waiting, failed or cancelled run. Successful steps are kept (their outputs go back into the context); the others run again, failed ones only if `rerun_failed`. Given the current `flow`, a changed definition (`flow_version`) is refused unless `force` |
| `cancel(run_id)` | Cancels an active run; for a run in another process it writes a cancel request (`cancel` file) that the other process's runner picks up; a waiting or stale run is marked cancelled |
| `wait(run_id, timeout)` | Waits for a background run and returns its `FlowResult` |
| `mark_interrupted()` | Marks runs left `running` by a process that died as failed (`error: interrupted`), e.g. on daemon start |

`RunStore` has `get`, `list(flow=, status=)`, `save_snapshot`, `append_event`,
`read_events(run_id, after_seq)`, `follow_events` (tails the log until
`run.finished`/`run.waiting`), `delete`, `purge(older_than)` and
`purge_expired()`. Finished runs (`success`, `failed`, `aborted`, `cancelled`)
are kept `flow.run_retention_days` days (user settings: `{"flow":
{"run_retention_days": 7}}`, default 7, 0 keeps them forever); waiting runs are
never purged. `geenii flow purge` runs it; the daemon does it on start and
once a day.

If an answer arrives just as a run suspends (the step already gave up waiting),
the run ends `waiting` without pending interactions; the runner then resumes it
right away.

---

## Running in the daemon

`FlowRunnerService` (`geenii/flow/daemon.py`) runs flows in the geenii daemon,
with these JSON-RPC methods (`DaemonClient().call(...)`):

| Method | Params | Does |
|---|---|---|
| `flow.start` | `definition` (the flow as a dict), `flow_path`, `user`, `input`, `vars`, `env`, `breakpoints`, `max_workers`, `run_id`, `shared_services`, `trigger` | Starts the run in a thread, or queues it. Returns `{run_id, status}` (`running` or `queued`) |
| `flow.answer` | `run_id`, `interaction_id`, `answer`, `resume` | `FlowRunner.answer()`: delivers it to a blocked step, or resumes a waiting run |
| `flow.cancel` | `run_id`, `reason` | Cancels a run (also a queued one) |
| `flow.resume` | `run_id`, `definition`, `force`, `rerun_failed` | Resumes a run in the background |
| `flow.list_active`, `flow.status` | | Active and queued runs; `status` adds the triggers, flow dirs and last purge |
| `flow.reload_triggers` | `dirs` (absolute project flow dirs to add) | Rescans the flows for cron and watch triggers |

The caller sends the definition, not a name: the daemon runs for one user and
doesn't know the caller's working directory. The routes and `flow run
--daemon` read the file, and send the shared service definitions they see
(`shared_services`) as well. Runs go to the user's `RunStore`; clients read
snapshots and events from there, since the daemon socket is request/response.

- At most `flow.max_concurrent_runs` runs (user settings, default 4) execute
  at the same time. Further runs are saved with status `queued` (event
  `run.queued`) and start in order. Resumed runs don't count against the limit.
- Steps may block for answers (`live_answers`): an `ask` tool approval of an
  agent step waits for `flow.answer` up to its timeout.
- On start, runs left `running` by a crash are marked failed
  (`error: interrupted`; resume them with `flow resume`), and expired runs are
  purged; the purge repeats once a day. On stop, active runs are cancelled.

### Triggers

```yaml
triggers:
  - id: nightly
    cron: "0 2 * * *"                # the daemon's local time
    input: {full: true}
  - webhook: true                    # POST /api/v1/flows/<name>/trigger
    secret: HOOK_TOKEN               # a declared secret: the caller sends its value
  - watch: ["~/inbox/*.csv"]         # globs; checked every `interval` seconds (default 5)
    interval: 10
```

Each trigger has exactly one of `cron`, `webhook`, `watch`, and optionally
`id`, `enabled`, `input`, `vars` and `env` for the run it starts. The run's
snapshot records the trigger (`trigger: {type, id}`).

- **cron** and **watch** triggers run in the daemon, for the flows in the
  user's flow dir (`~/.geenii/flows`) and the project flow dirs that clients
  added (`geenii flow runner --reload`, `POST /flow-runner/reload-triggers`).
  The daemon rescans the dirs every minute. A watch trigger's first check only
  records the files; later checks start a run when files are new or modified,
  with the input `{"changed": [paths]}` unless the trigger sets `input`.
- **webhook** triggers are called through the HTTP API with the token in the
  `X-Geenii-Token` header or `?token=`. The token is compared with the value of
  the trigger's `secret` (resolved in the server's environment); a webhook
  without a secret only needs API access (`flow validate` warns about it). The
  JSON body is the run input unless the trigger sets one.

---

## HTTP API

`geenii/server/flow_routes.py`, under `/api/v1`. Runs execute in the daemon
(the run routes answer 409 if it isn't running); the routes read the run
store directly.

| Method | Path | Does |
|---|---|---|
| GET | `/flows` | Flows of the user and the project, each with `source`, `description`, `steps`, `triggers`, `error` (unreadable file) and `last_run` |
| GET | `/flows/{name}` | `text` (the file as it is), `version` (also the `ETag`), `format`, `definition`, `diagnostics`, `order` |
| PUT | `/flows/{name}` | Create or replace from `{text, format}` or `{definition}`. With `If-Match: <version>` it fails with 412 if the file changed. Goes to the user flow dir unless the project has the flow, which is replaced in place. Syntax and structure errors: 422 with `diagnostics`; other diagnostics are returned with the saved flow |
| DELETE | `/flows/{name}` | |
| POST | `/flows/validate` | `{text}` or `{definition}` → `{valid, diagnostics, order}` |
| GET | `/flows/{name}/graph?format=mermaid\|dot&direction=LR` | The graph as text |
| GET | `/flow-processors` | `describe()` of every processor type: title, description, category, icon, aliases, config and output JSON schemas |
| GET | `/flow-services` | Service types (with config schemas and methods) and the shared definitions, each with `used_by` (the flows that use it) and `secrets` (name → set in the server's environment) |
| GET/PUT/DELETE | `/flow-services/{id}` | A shared service definition, like `/flows/{name}` |
| POST | `/flows/{name}/runs` | Start: `{input, vars, env, breakpoints, max_workers, run_id}` → `{run_id, status}` (201). With `Accept: application/x-ndjson` or `text/event-stream` the run's events are streamed until it finishes or waits |
| POST | `/flows/{name}/trigger` | Webhook trigger (see [Triggers](#triggers)) |
| GET | `/flow-runs?flow=&status=&parent=&limit=` | Run summaries, newest first; `status=waiting` lists the runs waiting for an answer |
| GET | `/flow-runs/{id}` | The snapshot |
| GET | `/flow-runs/{id}/steps/{step_id}` | One step: spec, status, result, the resolved config of its last attempt, its events |
| GET | `/flow-runs/{id}/events?after=&follow=` | Events after `after` (or `Last-Event-ID`) as NDJSON, or SSE (`id:` = seq, `event:` = type) with `Accept: text/event-stream`; with `follow` (default) until the run finishes or waits |
| POST | `/flow-runs/{id}/interactions/{iid}` | `{answer, resume}` → `{result: delivered\|resumed\|stored}`; an invalid answer is 400. With a streaming `Accept`, streams the continued run |
| POST | `/flow-runs/{id}/cancel` | Through the daemon, or (daemon not running) by marking a waiting run cancelled or requesting the cancel of a run in another process |
| POST | `/flow-runs/{id}/resume` | `{force, keep_failed}`; re-reads the flow file, so a changed flow needs `force` (else 409) |
| DELETE | `/flow-runs/{id}` | 409 while the run is running or queued |
| GET | `/flow-runner` | `flow.status` of the daemon |
| POST | `/flow-runner/reload-triggers` | Adds the project flow dir and rescans the triggers |

Streams are resumable: reconnect with `after=<last seq>` (or SSE's
`Last-Event-ID`) and nothing is lost.

---

## Loading flows from files

`Flow.from_file(path)` reads `.yaml`/`.yml`, `.json` or `.toml`, picked by
the file extension; `Flow.from_dict(data)` takes the same structure. YAML is
loaded with `yaml.safe_load`, and a syntax error raises `FlowError`.

The definition is strict (`FlowDefinition`, `extra="forbid"`): unknown keys at
the top level or in a step are errors, raised as `FlowDefinitionError` with
structured `diagnostics` (`severity`, `message`, `step_id`, `path`, e.g.
`steps.2.confg`). A flow without `name` gets the file name (without extension).

| Key | Meaning |
|---|---|
| `name`, `description`, `version` | |
| `inputs` | JSON schema of the flow input; checked when the run starts |
| `output` | The flow output, e.g. `${report.message}` or `{a: ${x.a}, b: ${y.b}}` |
| `vars` | Flow variables (`${vars.x}`) |
| `env`, `secrets`, `services` | See [Env, secrets and services](#env-secrets-and-services) |
| `policy` | See [Tool policy](#tool-policy) |
| `max_workers`, `fail_fast` | Parallelism, and whether a failure stops the whole flow |
| `edges`, `steps` | The graph |
| `triggers` | See [Triggers](#triggers) |
| `layout` | Editor data (node positions); ignored by the engine and by `version_hash()` |

Step keys: `id`, `processor`, `name` and `description` (for UIs), `config`,
`on_error`, `depends_on`, `timeout`, `pause_before`, `when`, `retry`, `foreach`.

`flow.validate()` checks a flow without running it and returns `Diagnostic`s:
the graph, unknown processors and services, step and service configs against
their config models (values with `${...}` references are skipped), references,
deprecated processor names, `pause_before` steps, `ask` policy rules, `when`
conditions, `foreach` values and webhook trigger secrets.

```yaml
name: example
max_workers: 2   # optional, default 1

vars:
  greeting: hello

# optional; edges usually come from `depends_on` on the steps
edges:
  - {from_step: greet, to_step: list}

steps:
  - id: greet
    processor: echo
    config:
      message: ${vars.greeting}

  - id: list
    processor: execute_command
    on_error: continue
    config:
      command: [docker, container, list, --all]

  # a Python script in its own interpreter; the step input
  # (greet's output, {"message": "hello"}) arrives as JSON on stdin
  - id: count
    processor: execute_script
    depends_on: [greet]
    config:
      json_output: true   # parse stdout as JSON into `result`
      script: |
        import json, sys
        data = json.load(sys.stdin)
        print(json.dumps({"words": len(data["message"].split())}))

  - id: report
    processor: echo
    depends_on: [greet, list, count]
    config:
      message: "${greet.message}: ${count.result.words} word(s)"
```

The same flow in TOML:

```toml
name = "example"
max_workers = 2
edges = [{ from_step = "greet", to_step = "list" }]

[vars]
greeting = "hello"

[[steps]]
id = "greet"
processor = "echo"
config = { message = "${vars.greeting}" }

[[steps]]
id = "list"
processor = "execute_command"
on_error = "continue"
config = { command = ["docker", "container", "list", "--all"] }

[[steps]]
id = "count"
processor = "execute_script"
depends_on = ["greet"]
config = { json_output = true, script = """
import json, sys
data = json.load(sys.stdin)
print(json.dumps({"words": len(data["message"].split())}))
""" }

[[steps]]
id = "report"
processor = "echo"
depends_on = ["greet", "list", "count"]
config = { message = "${greet.message}: ${count.result.words} word(s)" }
```

```python
from geenii.flow import Flow

result = Flow.from_file("examples/flow_example.yaml").run()
```

### Saving flows

`flow.to_dict()` returns the flow definition in the same structure, and
`flow.to_json()` returns it as a JSON string. `flow.to_file(path)` writes it to
a `.yaml`/`.yml`, `.json` or `.toml` file that `from_file()` can read again. Step fields with
default values are left out, and only explicit edges are written (edges from
`depends_on` stay on the steps). TOML can't store `None` values, so use `.json` for
flows whose config contains `None`.

To save a run together with its results, see [Snapshots](#snapshots).

### Snapshots

`run(snapshot=...)` saves the state of the run as a `FlowSnapshot`. Pass a
file path to write it as JSON, or a callback to get the `FlowSnapshot` object
itself:

```python
result = flow.run(input_data={"n": 1}, snapshot="run.json")

snap = FlowSnapshot.load("run.json")
snap.status  # "success"
snap.get("a").output  # output of step "a"
snap.to_flow()  # the Flow again
```

A snapshot is taken when the run starts, after steps finish, and once more
when the run ends. Each snapshot replaces the last one. The file is written to
a temporary file and then renamed, so another process reading it never sees a
half-written file. The callback is called from the thread that runs the flow.
An error while saving is logged as a warning and doesn't stop the flow.

`FlowSnapshot` fields:

| Field | Meaning |
|---|---|
| `context_id` | Context id of the run |
| `flow` | The flow definition (`Flow.to_dict()`) |
| `input` | The flow input; a value that isn't JSON serializable is written as `str()` |
| `status` | `"running"` until the run ends, then the flow status (`waiting` for a suspended run) |
| `started_at`, `updated_at`, `finished_at` | UTC timestamps |
| `steps` | `StepResult`s of the finished steps in execution order; at the end, skipped steps too |
| `running` | Ids of steps that were running at the time of the snapshot |
| `pending` | Ids of steps that hadn't started yet |
| `flow_name`, `flow_version`, `flow_path` | The flow's name, `version_hash()` and file |
| `owner`, `pid` | The run store user, and the process running the flow |
| `vars`, `env`, `env_overrides`, `breakpoints` | What the run was started with (secrets masked) |
| `interactions`, `answers` | Interactions requested so far, and the answers by id (`pending_interactions` lists the unanswered ones) |
| `attempts` | Attempts per step id |
| `output`, `error` | The flow output and a run-level error |

Snapshots are taken when the run starts, right before steps start (they are
listed in `running`), after steps finish, and when the run ends. Secret values
are masked.

Without snapshots, the run's results are still in the returned `FlowResult`,
a pydantic model: `result.model_dump_json(indent=2)` gives the status, outputs,
errors and durations of all steps, but not the flow definition or the input.
This is what `geenii flow run --json` prints.

### Flow directories

Flow files can be kept in two directories, returned by `config.flow_dirs()`
(duplicates removed):

1. `~/.geenii/flows` — your own flows
2. `$GEENII_WORKING_DIR/.geenii/flows` — the project's flows

`init_flow_registry()` (`geenii/g.py`) builds a `FlowRegistry`
(`geenii/flows.py`) with `load_all_from_dir()` for each existing directory. It
lists every file ending in `.yaml`, `.yml`, `.json` or `.toml`, sorted by
name, as a `FlowSpec(name, filepath, source)`; the name is the file name without
its extension. Files are not parsed, so an invalid flow is only noticed when it
is run or validated. `registry.get(name)` returns the flow with that name; the
project's directory overrides the user's. `geenii flow list` prints the flows
(`unique()`), and `run`, `validate` and `graph` take a name or a file path.

---

## Built-in processors

### `echo`

Returns `{"message": ...}`. It returns the configured `message`, or the step
input if no message is set. Useful for building values and in tests.

| Config | Default |
|---|---|
| `message` | `None` (use the step input) |

### `execute_command`

Runs a command in a subprocess and waits for it to finish. While it runs, each
line of output is emitted as a `stdout` or `stderr` event (without the line
ending), so `geenii flow run` prints it as it arrives. A partial line without a
newline is emitted only when the newline or the end of the output arrives. A
program that buffers its output when it isn't writing to a terminal may emit
lines only when its buffer fills or the program exits.

| Config | Default | Meaning |
|---|---|---|
| `command` | required | `str` or `list[str]` |
| `shell` | `false` | Run through the shell; a list command is joined with `shlex.join` |
| `cwd` | `None` | Working directory |
| `env` | `None` | Extra variables, merged over the current environment and the flow's declared env |
| `stdin` | `None` | Text sent to stdin |
| `timeout` | `None` | Seconds; on timeout the process is killed and the step fails |
| `check` | `false` | Fail the step on a non-zero exit code |

Without `shell`, a string command is split with `shlex.split`. When the step
is cancelled (timeout, `ctx.cancel()`, `fail_fast`), the process is killed.
Output: `{"stdout", "stderr", "rc"}`.

### `execute_pm_command`

Starts the command as a background process of the
[geenii daemon](processes.md#the-geenii-daemon-geeniidaemon)'s process
manager (`ProcessManagerClient`, actor `flow`), so the daemon must be running
(`geenii daemon start`). The process shows up in `geenii pm list` and keeps
its logs like any other process.

| Config | Default | Meaning |
|---|---|---|
| `command` | required | A string runs through the shell; a list is executed directly |
| `cwd` | `None` | Working directory |
| `env` | `None` | Extra variables, merged over the flow's declared env |
| `pid` | `None` | Custom process ID (auto-generated if omitted) |
| `wait` | `true` | Wait for the process to finish; with `false`, the step returns right after starting it and the process keeps running |
| `timeout` | `None` | With `wait`: kill the process and fail the step after this many seconds |
| `check` | `false` | With `wait`: fail the step unless the process completed (exit code 0) |
| `poll_interval` | `0.5` | Seconds between status and output polls while waiting |
| `socket` | `None` | Daemon socket (default: `GEENII_SOCKET` or the cache dir) |

While waiting, the step reads the process's output in 64 KiB chunks
(`pm.output` with `offset`/`limit`) and emits each new line as a `stdout` or
`stderr` event, as `execute_command` does. If the step fails while waiting
(timeout, the flow is stopping, or an error), it kills the process, so a
waiting step never leaves one behind. A process started with `wait: false` is
not stopped by the flow; stop it later, for example with a step running
`geenii pm kill ${step.process_id}`.

Output: `{"process_id", "system_pid", "state", "rc", "stdout", "stderr"}`.
`state` is the final state (`completed`, `failed`, `killed` or `orphaned`).
With `wait: false` it is the state right after starting (`running`), and
`rc`, `stdout` and `stderr` are `null`.

`examples/pm_flow_example.yaml` starts a web server in the background, runs a
build in the foreground, checks the server and stops it again.

### `execute_script`

Runs a Python script in a **separate interpreter** (`<python> -u -c`), so a
broken script can't affect the runner. The interpreter is the `python` option,
else `sys.executable`; in a frozen geenii build (Nuitka, PyInstaller), where
`sys.executable` is the geenii binary, it is `python3` from `PATH`. The script is dedented, so indented
triple-quoted strings work. The step input is sent to the script as JSON on
stdin. Output is unbuffered and streamed as events, as for `execute_command`.

| Config | Default | Meaning |
|---|---|---|
| `script` | required | Python source |
| `args` | `[]` | Available as `sys.argv[1:]` |
| `cwd`, `env`, `timeout` | `None` | As for `execute_command` |
| `check` | `true` | Fail the step on a non-zero exit code |
| `json_output` | `false` | Parse stdout as JSON into `result` |
| `python` | `None` | Interpreter to use (see above) |

Output: `{"stdout", "stderr", "rc", "result"}`.

### `read_file`

Reads a text file.

| Config | Default | Meaning |
|---|---|---|
| `path` | required | File path; `~` is expanded, and a relative path is relative to the current working directory |
| `format` | `"auto"` | How to parse the text into `data`: `"text"` (no parsing), `"json"`, `"toml"`, `"lines"` (a list of lines without line endings), or `"auto"`: `json` for `.json`, `toml` for `.toml`, otherwise `text` |
| `encoding` | `"utf-8"` | Text encoding |
| `max_size` | `None` | Fail the step if the file is larger than this many bytes |

Output: `{"path", "size", "text", "data"}`. `path` is the resolved absolute
path, and `size` is in bytes. `data` is `None` for the `text` format. A
missing file, a file that can't be decoded, or invalid JSON/TOML fails the
step.

### `http_request`

Sends an HTTP request with `httpx`. `read_http` is a deprecated alias: it still
works, with a `run.warning`.

| Config | Default | Meaning |
|---|---|---|
| `url` | required | |
| `method` | `"GET"` | |
| `headers`, `params` | `{}` | |
| `body` | `None` | Sent as JSON when set |
| `form` | `None` | Sent form-encoded |
| `content` | `None` | Sent as is (set a `Content-Type` header) |
| `timeout` | `30.0` | Seconds |
| `raise_for_status` | `true` | Fail the step on 4xx/5xx responses |

Set at most one of `body`, `form` and `content`. Output: `{"status", "headers",
"text", "data"}`. `data` is the parsed body when the response content type is
JSON, otherwise `None`. For a configured API with auth, use the `http` service.

### `interaction`

Asks the user; see [Interactions and breakpoints](#interactions-and-breakpoints).
Config: `kind` (`approve`), `prompt`, `choices`, `schema`, `default`,
`timeout`, `secret`, `key` (interaction id within the step, default `answer`),
`on_reject` (`fail` or `false`). Output: the answer.

### `service_call`

Calls a callable (`@service_method`) method of a service. Config: `service`
(id), `method`, `args` (keyword arguments). Output: the method's result.

### `llm`

One completion of a language model, through `geenii.ai.generate_chat_completion`
(usage is recorded in the usage stats with source `flow:<flow name>`, task
`flow.llm`).

| Config | Meaning |
|---|---|
| `model` | `provider:model`; default: the default completion model |
| `system` | System prompt, or a list of them |
| `prompt` | The prompt; default: the step input as text (JSON for structured input) |
| `messages` | Earlier messages: `[{role, content}]` |
| `temperature`, `top_p`, `max_tokens` | |
| `json_schema` | Ask for JSON matching this schema. The answer is parsed (also from a ```` ```json ```` block) and checked; a mismatch fails the step |

Output: `text`, `data` (parsed JSON), `model`, `usage`. Emits `step.llm`.

### `agent`

Runs an agent from the agent registry (or a plugin agent, or `default`) on a
task until it answers, with a fresh short-term memory.

| Config | Meaning |
|---|---|
| `agent` | Agent name |
| `prompt` | The task; default: the step input as text |
| `model` | Use this model instead of the agent's |
| `tools` | Globs: only these of the agent's tools |
| `policy` | Narrows the flow's [tool policy](#tool-policy) |
| `max_turns` | Maximum number of model calls and tool rounds |
| `approval_timeout` | Seconds an `ask` approval waits (default 300) |

The agent's messages are streamed as `step.data` events, its tool calls as
`step.tool_call` events, and its usage as one `step.llm` event. Output:
`text` (the last answer), `data` (a JSON answer), `messages`, `usage`. An
error message of the agent fails the step.

### `tool`

Calls a tool: a built-in one (`read`, `write`, `bash`, `web_fetch`), a plugin
tool, or an MCP tool (`mcp:<server>/<tool>`). Config: `tool`, `arguments`,
`approve`, `policy`, `cwd`, `fail_on_error` (default true). The flow env is the
tool's env; declared secrets are redacted in the tool log. Output: `text`,
`data` (structured content), `is_error`.

### `mcp_tool`

Calls a tool on an MCP server. Config: `service` (an `mcp` service) or `server`
(a server of the geenii MCP config, opened as a service of the run), `tool`,
`arguments`, `approve`, `policy`, `fail_on_error`. Output: `content` (text
parts joined), `structured`, `is_error`.

### `mcp_resource`

Reads a resource. Config: `service` or `server`, `uri`. Output: `uri`, and
`text` for text resources or `base64` for binary ones.

### `transform`

Reshapes data without a script. Config: `value` (any structure); the output is
`value` with its `${...}` references resolved:

```yaml
- id: summary
  processor: transform
  depends_on: [build, test]
  config:
    value: {version: "${build.data.version}", passed: "${test.returncode}", notes: [a, "${vars.note}"]}
```

### `write_file`

Writes a file. Config: `path`, `content` (default: the step input), `format`
(`auto`: text for strings, else by extension: JSON, YAML or TOML; JSON if
unknown), `mode` (`overwrite`, written atomically; `append`; `create`, which
fails if the file exists), `encoding`, `mkdirs` (default true). Output:
`path`, `size`.

### `flow`

Runs a sub-flow; see [Sub-flows](#sub-flows).

---

## Writing a processor

Subclass `FlowProcessor` and register it under a name. Steps then use it with
`processor="greet"`:

```python
import pydantic
from geenii.flow import FlowProcessor, StepEvent, register_processor


class GreetConfig(pydantic.BaseModel):
    name: str
    shout: bool = False


class GreetOutput(pydantic.BaseModel):
    text: str


@register_processor("greet")
class GreetProcessor(FlowProcessor):
    config_model = GreetConfig  # optional: validates config into self.config
    output_model = GreetOutput  # optional: validates the returned output

    def process(self, input_data, ctx):
        text = f"hello {self.config.name}"
        yield StepEvent("log", text)  # progress events (optional)
        if not text:
            ctx.abort("nothing to say")  # stop the whole flow
        return GreetOutput(text=text.upper() if self.config.shout else text)
```

Rules for processors:

- `process(input_data, ctx)` is a generator. What it **yields** becomes an
  event; what it **returns** is the step's output. A plain method that returns
  the output (no `yield`) also works.
- A new processor instance is created each time a step runs, with the step's
  config. Config references are resolved first, so `self.config` already holds
  the final values.
- Without `config_model`, `self.config` is the plain dict. Without
  `output_model`, the returned value is stored as is. It should be plain data
  (dicts, lists, scalars) so that later references can traverse it.
- Raise an exception to fail the step. Its `on_error` decides what happens
  next.
- `ctx` is a `StepContext`: the run's `FlowContext` plus the step's
  `step_id`, `attempt` and cancel flag. It gives access to `ctx.id` (the context id), `ctx.input`, `ctx.vars`,
  `ctx.results` (outputs by step id), `ctx.emit(type, data)` (becomes
  `step.<type>`), `ctx.warn(message)`, `ctx.abort(reason)`, `ctx.stopping`
  (the run is stopping or the step timed out), `ctx.interact(...)`,
  `ctx.service(id, cls)`, `ctx.env_values()`, `ctx.policy` and `ctx.logger`.
- A processor may run in a worker thread (with `max_workers > 1`), so don't
  rely on thread-local state or signal handlers. Long-running processors should
  check `ctx.stopping` now and then, or yield events (the engine stops a
  cancelled generator at its next event).
- Optional class attributes for routes and UIs: `title`, `category`, `icon`.
  `Cls.describe()` returns them with the docstring and the JSON schemas of
  `config_model` and `output_model` (`geenii flow processors --json`).

### Processor types and lookup

- `@register_processor("name")` adds the class to a module-level registry. The
  built-in processors register when `geenii.flow.processor` is imported, which
  `get_step_processor_class()` and `list_processor_types()` do on first use. A
  custom processor only needs its module to be imported before the flow runs
  (on the command line: `--processor-module`).
- `@register_processor("name", aliases=["old_name"])` also registers
  deprecated names; using one emits a `run.warning`.
- A `processor` value containing `:` (`"mypkg.processors:GreetProcessor"`) is
  imported with `importlib` and doesn't need to be registered. This is the way
  to use custom processors from flow files without `--processor-module`.
- An unknown processor, or a class that isn't a `FlowProcessor`, fails the step
  with a `FlowError`.

---

## Limitations

- Parallel steps run in threads, not processes. A step that blocks without
  yielding events or checking `ctx.stopping` can't be interrupted by a timeout
  or cancel.
- `foreach` items run one after the other, not in parallel.
- MCP progress and log notifications of a tool call are not passed on as
  step events yet, and `flow validate` doesn't check MCP tool names against
  the server.
- Edges are not inferred from `${...}` references; use `depends_on` or
  explicit edges.
- A suspended step runs again from the start on resume.
