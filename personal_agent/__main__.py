from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
import time
from uuid import UUID

import psycopg

from .catalog import load_catalog
from .goals import TASK_TYPE as GOAL_TASK_TYPE, GoalTask, goal_input
from .runner import TaskError, Worker
from .store import Database


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def poll_interval(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return seconds


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Local Personal Agent task runner")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="initialize the PostgreSQL schema")

    commands.add_parser("tools", help="list capability contracts and their supported goals")

    goal = commands.add_parser("goal", help="find and run a compatible toolchain from a goal")
    goal.add_argument("--inputs", type=Path, required=True, help="JSON object keyed by artifact type")
    goal.add_argument("--request", help="plain-language goal matched against the tool catalogue")
    goal.add_argument("--target", help="explicit artifact type to produce")
    goal.add_argument("--allow", action="append", default=[], help="permission requested for this goal")

    worker = commands.add_parser("worker", help="process queued and expired runs")
    worker.add_argument("--once", action="store_true", help="process at most one task then exit")
    worker.add_argument("--lease-seconds", type=positive_int, default=120)
    worker.add_argument("--poll-seconds", type=poll_interval, default=1.0)
    worker.add_argument("--allow", action="append", default=[], help="permission granted by this worker")

    status = commands.add_parser("status", help="read the durable task status")
    status.add_argument("run_id", type=UUID)

    result = commands.add_parser("result", help="read a compiled goal's persisted output artifact")
    result.add_argument("run_id", type=UUID)
    result.add_argument("--output", type=Path, help="export the artifact to a new file")
    return root


def _catalog():
    modules = [name.strip() for name in os.environ.get("PERSONAL_AGENT_TOOL_MODULES", "").split(",") if name.strip()]
    return load_catalog(modules)


def _write_output(content: str, path: Path | None) -> None:
    if path is None:
        sys.stdout.write(content)
    else:
        with path.open("x", encoding="utf-8") as file:
            file.write(content)


def main(argv: list[str] | None = None) -> int:
    root = parser()
    args = root.parse_args(argv)
    dsn = os.environ.get("DATABASE_URL")
    if not dsn and args.command != "tools":
        root.error("set DATABASE_URL to a local PostgreSQL connection string")

    try:
        if args.command == "tools":
            print(json.dumps([
                {"name": tool.name, "version": tool.version, "inputs": tool.inputs, "output": tool.output,
                 "description": tool.description, "aliases": tool.aliases, "permissions": sorted(tool.permissions),
                 "effect": tool.effect, "cost": tool.cost}
                for tool in _catalog().values()
            ], ensure_ascii=False, indent=2))
            return 0

        database = Database(dsn)
        if args.command == "init":
            database.initialize()
        elif args.command == "goal":
            try:
                inputs = json.loads(args.inputs.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise TaskError(f"Goal inputs must be a UTF-8 JSON object: {exc}") from exc
            payload = goal_input(inputs, request=args.request, target=args.target, grants=args.allow)
            print(database.enqueue(GOAL_TASK_TYPE, payload, task_version=GoalTask.version))
        elif args.command == "worker":
            tasks = {
                GOAL_TASK_TYPE: GoalTask(_catalog(), grants=args.allow),
            }
            worker = Worker(database, tasks, args.lease_seconds)
            while True:
                run_id = worker.run_once()
                if run_id is not None:
                    run = database.get(run_id)
                    if run is not None:
                        print(f"{run.id} {run.status}", flush=True)
                        if run.error:
                            print(run.error, file=sys.stderr)
                        if args.once:
                            return 0 if run.status == "succeeded" else 1
                if args.once:
                    return 0
                if run_id is None:
                    time.sleep(args.poll_seconds)
        elif args.command == "status":
            run = database.get(str(args.run_id))
            if run is None:
                raise TaskError("Task run is not in the database")
            payload = {
                "run_id": run.id,
                "task_type": run.task_type,
                "task_version": run.task_version,
                "status": run.status,
                "checkpoint": run.step,
                "output": run.output,
                "error": run.error,
            }
            if run.task_type == GOAL_TASK_TYPE:
                payload["progress"] = {
                    "target": run.data.get("target"),
                    "root_artifacts": run.data.get("root_artifacts", []),
                    "plan": run.data.get("plan", []),
                    "completed_tools": run.data.get("completed", 0),
                }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif args.command == "result":
            run = database.get(str(args.run_id))
            if run is None or run.task_type != GOAL_TASK_TYPE or run.status != "succeeded" or run.output is None:
                raise TaskError("Goal run has no completed artifact")
            value = run.output["value"]
            content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2) + "\n"
            _write_output(content, args.output)
    except KeyboardInterrupt:
        if args.command == "worker":
            print("Worker interrupted. A later worker can reclaim the run after the lease expires.", file=sys.stderr)
        return 130
    except (TaskError, psycopg.Error, OSError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
