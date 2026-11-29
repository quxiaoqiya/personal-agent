# Personal Agent

[简体中文](README.zh-CN.md) · [Quick start](#quick-start) · [Add your own tools](#add-your-own-tools)

![Personal Agent bringing goals, inputs, and reusable tools together](assets/personal-agent-cover.png)

Personal Agent is a local, general-purpose agent runtime for work you define. Give it a goal and the inputs you have. It compiles a toolchain from your registered capabilities, executes it, and saves its progress in PostgreSQL.

The same runtime can summarize expenses, prepare a household inventory, or turn meeting notes into an action list. Each workflow becomes available when you register the capabilities it needs. You can reuse those capabilities across tasks and start from any intermediate output you already have.

## How it works

![Workflow illustration showing a goal and input artifacts feeding a compiler, a toolchain, and a checkpointed result](assets/toolchain-workflow.png)

1. **Describe the result.** Submit a request that matches a registered goal alias, or name the target artifact type directly. Supply the available inputs as a JSON object keyed by artifact type.
2. **Compile the toolchain.** Each capability declares its required inputs, output type, cost, and permissions. The compiler searches for the lowest declared-cost chain that can produce the target within the available permissions and planning budget.
3. **Execute and resume.** The worker stores the versioned plan and each committed intermediate result in PostgreSQL. A restarted worker can resume an expired run's checkpoint and skip completed tools.
4. **Inspect the result.** Read the compiled plan and execution progress with `status`, then retrieve the saved artifact with `result`.

## Quick start

Install Python 3.9 or newer and make a PostgreSQL database available. The commands below use the included Docker Compose service from the repository root. If you already have PostgreSQL, point `DATABASE_URL` at your development database.

```sh
docker compose up -d --wait db
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export DATABASE_URL='postgresql://agent:agent_local@127.0.0.1:55432/personal_agent'
export PERSONAL_AGENT_TOOL_MODULES=personal_agent.starter_tools
python -m personal_agent init
python -m personal_agent tools
```

Submit an expense summary from the sample CSV, then process the queued run.

```sh
RUN_ID=$(python -m personal_agent goal \
  --request 'Prepare an expense summary' \
  --inputs examples/expense-goal-input.json)
python -m personal_agent worker --once
python -m personal_agent status "$RUN_ID"
python -m personal_agent result "$RUN_ID" --output expenses.md
```

The sample starts with `expense.csv` and compiles three tools to parse the file, group expenses, and render Markdown. If you already have `expense.totals`, the same goal can compile just the rendering tool. To try a different workflow, use `--request 'Extract meeting action items'` with [the meeting sample](examples/meeting-goal-input.json). Its toolchain extracts items explicitly marked in the notes and renders an action list.

Running `worker` without `--once` keeps it listening for queued work. `result` prints a saved string as text and serializes other values as JSON. Use `--target expense.report` in place of `--request` to select the output type explicitly. When aliases match multiple targets or no compatible toolchain exists, inspect the error with `status`.

## Add your own tools

Put a trusted Python module on your import path and export a tuple of `Capability` objects named `CAPABILITIES`. For example, save the module below as `inventory_tools.py` in the repository root or another directory on `PYTHONPATH`.

```python
from personal_agent.compiler import Capability


def count_items(artifacts):
    return len(artifacts["inventory.items"])


CAPABILITIES = (
    Capability(
        "inventory.count",
        1,
        ("inventory.items",),
        "inventory.count",
        count_items,
        aliases=("count inventory items",),
    ),
)
```

Register the module, then submit a goal with a JSON input file containing `{"inventory.items": ["batteries", "tape"]}`.

```sh
export PERSONAL_AGENT_TOOL_MODULES=personal_agent.starter_tools,inventory_tools
python -m personal_agent tools
RUN_ID=$(python -m personal_agent goal \
  --request 'Count inventory items' --inputs inventory.json)
python -m personal_agent worker --once
python -m personal_agent result "$RUN_ID"
```

Tools receive their declared input artifacts and return JSON-compatible values. A tool that requires permission runs when the goal requests it with `goal --allow SCOPE` and the worker grants it with `worker --allow SCOPE`. For a tool declared as `idempotent_write`, use the supplied `__operation_id` to deduplicate writes, including replay after an interrupted checkpoint. Increment the capability version when its implementation or contract changes. The worker checks the saved tool versions and current permissions before resuming.

## Run the tests

```sh
export TEST_DATABASE_URL="$DATABASE_URL"
python -m unittest discover -s tests -v
```

PostgreSQL integration tests use temporary schemas and run when `TEST_DATABASE_URL` is set. They cover toolchain selection across workflows, extension loading, checkpoint recovery, permission revocation, and idempotent replay.
