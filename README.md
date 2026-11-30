# Personal Agent

English · [简体中文](README.zh-CN.md) · [Quick start](#quick-start) · [How the compiler chooses a toolchain](#how-the-compiler-chooses-a-toolchain) · [Add your own tools](#add-your-own-tools)

**Personal Agent is a general-purpose Python and PostgreSQL runtime for personal workflows.** Give it a goal, the inputs you already have, and the permissions it can use for that run. A worker finds a sequence of registered Python tools that can produce the result and saves each tool's output in PostgreSQL.

Ask for an expense summary and give the agent a CSV. It parses the rows, groups the amounts by category, and renders a report. Give it category totals for the same request and it runs only the renderer. Ask for action items from meeting notes and the same worker uses a different set of tools. To support a new workflow, you describe what its tools consume and produce. The compiler can then use them wherever those inputs are available.

![A person arranging documents, spreadsheets, calendars, and checklists into personal workflows](assets/personal-agent-cover.png)

## Quick start

Run these commands from the repository root with Python 3.9 or later. The included Docker Compose service runs PostgreSQL 17 on local port 55432. If you have PostgreSQL already, skip the Compose command and set `DATABASE_URL` to a development database where your role can create tables.

```sh
docker compose up -d --wait db
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
export DATABASE_URL='postgresql://agent:agent_local@127.0.0.1:55432/personal_agent'
export PERSONAL_AGENT_TOOL_MODULES=personal_agent.starter_tools
python -m personal_agent init
python -m personal_agent tools
```

`init` creates the task table. `tools` lists the configured tools, their inputs and outputs, goal aliases, and required permissions. The starter module registers five local tools. Both sample workflows run without a model API key.

```sh
RUN_ID=$(python -m personal_agent goal \
  --request 'Prepare an expense summary' --inputs examples/expense-goal-input.json)
python -m personal_agent worker --once
python -m personal_agent status "$RUN_ID"
python -m personal_agent result "$RUN_ID"
```

`goal` returns a run UUID. This example assumes an empty queue because `worker --once` claims the next eligible run. After success, `status` shows `expense.report` as the target and `3` under `progress.completed_tools`. The last command reads the saved report. The starter renderer uses Chinese labels for category, count, and total. To export the report to a new file, use `result "$RUN_ID" --output expenses.md`. [Sample input](examples/expense-goal-input.json)

| 类别 | 笔数 | 合计 |
|---|---:|---:|
| 交通 | 2 | 20.00 |
| 餐饮 | 1 | 38.20 |
| 总计 | 3 | 58.20 |

## How it works

![Goal and input artifacts enter a compiler, then a worker runs the selected tools and checkpoints their outputs](assets/toolchain-workflow.png)

| Stage | What happens to the expense request | Source |
|---|---|---|
| Submit | The CLI validates a JSON object keyed by artifact type, writes the request, inputs, and requested permissions to PostgreSQL, and returns the UUID. The run starts as `queued`. | [CLI](personal_agent/__main__.py) · [Storage](personal_agent/store.py) |
| Resolve and compile | The worker claims the run. Its catalog maps the phrase “expense summary” to `expense.report`. The compiler looks for a chain that can produce it from `expense.csv`. | [Catalog](personal_agent/catalog.py) · [Compiler](personal_agent/compiler.py) |
| Execute | The worker saves the plan, then calls `expense.parse_csv`, `expense.group_totals`, and `expense.render_report` in order. It commits each output together with the number of completed tools. | [Goal execution](personal_agent/goals.py) · [Starter tools](personal_agent/starter_tools.py) |
| Read the result | Once the target exists and all planned tools have completed, the worker stores the target name, plan, and final value and marks the run `succeeded`. That UUID can retrieve the report later. | [Worker](personal_agent/runner.py) · [Storage](personal_agent/store.py) |

An **artifact type** is a name that tools use to exchange data. In this example, successive outputs are `expense.rows`, `expense.totals`, and `expense.report`. The compiler matches those names. The values are JSON, and tool authors validate the fields and any business rules such as units or currency. The expense parser accepts decimal amounts as text, and the grouping tool uses decimal arithmetic. Reuse an existing type name when your data source agrees on both structure and meaning.

## How the compiler chooses a toolchain

1. **Resolve the target.** Pass `--target expense.report` to select an artifact directly. With `--request`, the worker looks for a declared alias such as “expense summary” in a longer phrase or accepts a complete output type name. English and Chinese aliases work. If a request matches different targets, `status` shows the ambiguity. You can resubmit with an explicit `--target`.
2. **Filter the tools.** A tool qualifies only when both the goal and the worker grant its required permissions. Starting from the input types, the compiler computes which outputs it can reach, then works backward from the target to narrow the search to relevant dependencies. A tool with multiple inputs becomes eligible once every input is available.
3. **Find the lowest-cost path.** Each search state represents the set of artifact types available so far. A tool adds one new type. A priority queue ranks paths by the sum of their declared `cost` values, breaking ties in favor of fewer tools. Costs are positive integers and default to 1. The search can record up to 4,096 states. If the target is unreachable or the search hits that limit, `status` reports the reason in `error`.
4. **Save the plan.** Each entry records the tool name, version, inputs, output, cost, permissions, and effect. An existing intermediate artifact lets the compiler skip the tools that would produce it. If the input already contains the explicit target, the plan has zero steps.

Try the expense request again in the same database, this time supplying category totals. The new run's `progress.plan` contains a single tool, `expense.render_report`.

```sh
printf '%s\n' '{"expense.totals":[{"category":"交通","count":2,"amount":"20.00"}]}' > totals.json
SHORT_ID=$(python -m personal_agent goal --target expense.report --inputs totals.json)
python -m personal_agent worker --once
python -m personal_agent status "$SHORT_ID"
```

One test registers three routes to a report. With raw data and context, the compiler chooses an extractor and a join tool with a combined cost of 2. With raw data alone, it selects a direct tool costing 8. Granting the required permission makes a direct tool costing 1 eligible. Authors choose these weights to express trade-offs such as the cost of a remote call. [Path selection test](tests/test_toolchain.py)

## Checkpoints and recovery

PostgreSQL stores one row per run in `pa_task_runs`. The `input_data` column holds the original request and inputs. The `data` column holds the plan, available artifacts, and completed tool count. A successful run stores its deliverable in `output`.

In `status`, `checkpoint` counts execution phases. At `0`, the worker has yet to commit a plan. At `1`, the plan is saved and tools can run. At `2`, the worker has committed the execution phase. For progress within a phase, read `progress.completed_tools`. In a three-tool plan, `checkpoint=1` and `completed_tools=2` mean the first two outputs are available and the third has yet to be committed.

Workers claim runs using `FOR UPDATE SKIP LOCKED`. Each claim gets a new lease token. To commit a checkpoint or final result, the worker locks the row and checks both the token and its expiry. It renews the lease before calling a tool and again when it saves progress. The default lease is 120 seconds. For long external calls, set the tool's timeout below `--lease-seconds`. Running `python -m personal_agent worker` continuously polls the queue and can reclaim an interrupted run after its lease expires. [Lease and transaction code](personal_agent/store.py)

| When an interruption or failure occurs | What happens next |
|---|---|
| A worker stops after committing a tool's output and progress. | The next worker reclaims the same UUID and continues with the first unfinished tool using the saved artifacts. |
| An external write succeeds and the worker stops before committing the local checkpoint. | The tool may run again. A tool declared as `idempotent_write` receives the same `__operation_id` on replay. Its connector must use that key to deduplicate the write at the destination or recover the original receipt. |
| A replacement worker lacks a required permission, or a pending tool's version or contract differs from the saved plan. | The run ends as `failed`. Read the error with `status`, correct the configuration, and submit a new run. Ordinary exceptions raised by tools also mark a run as failed. |

A write tool must declare at least one permission. For example, a goal requests `notes.write` with `goal --allow notes.write` and the worker grants it with `worker --allow notes.write`. The operation ID combines the run UUID and the zero-based position in the plan. It stays stable across attempts at that step. The lease protects the local commit, and the receiving system enforces deduplication of external writes. [Tool invocation and operation IDs](personal_agent/goals.py)

## Add your own tools

Suppose you want an inventory summary from a list of items and a warehouse name. One tool counts the items. A second tool combines that count with the warehouse name. Save this provider as `inventory_tools.py` in the repository root.

```python
from personal_agent.compiler import Capability


def count_items(values):
    items = values["inventory.items"]
    if not isinstance(items, list):
        raise ValueError("inventory.items must be a list")
    return len(items)


def format_summary(values):
    return f"{values['warehouse.name']}: {values['inventory.count']}"


CAPABILITIES = (
    Capability(
        name="inventory.count_items", version=1, inputs=("inventory.items",),
        output="inventory.count", invoke=count_items,
    ),
    Capability(
        name="inventory.format_summary", version=1,
        inputs=("inventory.count", "warehouse.name"),
        output="inventory.summary", invoke=format_summary,
        aliases=("库存摘要", "inventory summary"),
    ),
)
```

```sh
export PERSONAL_AGENT_TOOL_MODULES=personal_agent.starter_tools,inventory_tools
printf '%s\n' '{"inventory.items":["tape","batteries"],"warehouse.name":"North"}' > inventory.json
RUN_ID=$(python -m personal_agent goal --request 'Inventory summary' --inputs inventory.json)
python -m personal_agent worker --once
python -m personal_agent result "$RUN_ID"
```

The result is `North: 2`. If another system already gives you `{"inventory.count":2,"warehouse.name":"North"}`, the same goal needs only `inventory.format_summary`. The same input mechanism can carry a user's preference. For example, a formatter that accepts `report.language` could let the caller choose the language for each run.

List trusted providers in `PERSONAL_AGENT_TOOL_MODULES`, separated by commas. Each module must be importable by Python and export a list or tuple named `CAPABILITIES`. Tool names must be unique across providers. Each tool gets a JSON copy of its declared inputs and returns a JSON-compatible value. Provider code runs with the worker process's privileges. Increment `version` when behavior or the data contract changes so that a worker can detect a change before running a pending step. [Provider loader](personal_agent/catalog.py) · [Capability contract](personal_agent/compiler.py)

## Run the tests

```sh
export TEST_DATABASE_URL="$DATABASE_URL"
python -m unittest discover -s tests -v
```

The suite contains two compiler tests and six PostgreSQL integration tests. The database role needs permission to create schemas. Each integration test creates and cleans up its own schema. If `TEST_DATABASE_URL` is unset, the six integration tests are skipped.

You can run the two recovery tests separately. In the checkpoint test, a tool adds 1 to an input of 5 and commits 6 before the simulated shutdown. The replacement worker runs only the multiplication step and returns 12. In the write-replay test, the worker stops after an external write and before the local checkpoint. The tool is called twice with the same operation ID, and the simulated destination records one write. [Acceptance tests](tests/test_toolchain.py)

```sh
python -m unittest discover -s tests -v \
  -k test_resume_skips_tool_with_committed_output \
  -k test_replayed_write_reuses_operation_id_after_uncommitted_checkpoint
```

To try a second domain, repeat the quick start run with `--request 'Extract meeting action items'` and `--inputs examples/meeting-goal-input.json`. The plan calls `meeting.extract_actions` and then `meeting.render_report`. The result contains the two tasks explicitly marked with `TODO:` or `行动项：` in the notes. [Meeting sample](examples/meeting-goal-input.json)

## Roadmap for personalization and research

The public runtime provides tool registration, goal compilation, permissions, checkpointed execution, and result retrieval. Users can already choose tools, inputs, goal aliases, and per-run permissions. The designs below build on those interfaces. Each row describes proposed work and a way to test it.

| Planned feature | Where it fits | Acceptance criterion |
|---|---|---|
| Onboarding, ongoing user profiling, personality, and language | Collect goals, communication preferences, and grants at setup. Record the source and context of preferences inferred from later use. Apply task preferences during planning and personality and language settings during rendering. | Changing only the tone or language preserves facts and numbers for a fixed plan and inputs. An explicit request for this run takes precedence over a previously inferred preference. |
| Web search and source verification | Register separate tools to search, fetch original sources, locate quotations, and verify claims. If the evidence leaves a gap, issue follow-up searches within a budget and save sources and excerpts as retrievable artifacts. | Given conflicting sources, a report quotes the originals, identifies the disagreement, and flags unresolved questions when it exhausts the search budget. |
| Recursive self-improvement (RSI) | Extend the existing run snapshots with a record of individual tool calls and feedback on their outcomes. Use that history to identify recurring failures, propose versioned changes, and compare candidates through replay and held-out tasks. Use independent cases to evaluate the policy that proposes changes. | The system proposes improvements without requiring correction after each run. Only candidates that pass predefined checks are used for future tasks. An injected regression triggers a rollback to the prior version. |

Consider a proposed weekly research digest. A user could set a default of “a short report in Chinese, with priority given to papers that publish their data.” The search tool would use the data preference to rank papers. A verification tool would extract each paper's methods, results, and limitations and retain original quotations for key claims. When two papers use different experimental conditions, the digest would explain which results can be compared.

Today the compiler builds one bounded, sequential plan per run. Following up on missing evidence would require a controller that reads a saved evidence gap and submits the next search within a budget. Across runs, the RSI loop would evaluate which search strategy works better. The language preference would apply when rendering the report.
