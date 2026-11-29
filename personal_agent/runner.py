from __future__ import annotations

from dataclasses import replace
from typing import Callable, Mapping, Protocol

import psycopg

from .store import Database, LeaseLost, Run


class TaskError(Exception):
    """A task cannot complete with the available input or evidence."""


class Task(Protocol):
    """Versioned task whose steps return their full checkpoint data."""

    version: int
    steps: tuple[Callable[[Database, Run], dict], ...]

    def result(self, run: Run) -> dict: ...


class Worker:
    def __init__(self, database: Database, tasks: Mapping[str | tuple[str, int], Task], lease_seconds: int = 120):
        self.database = database
        self.tasks = tasks
        self.lease_seconds = lease_seconds

    def run_once(self, *, after_step: Callable[[Run, int], None] | None = None) -> str | None:
        run = self.database.claim(lease_seconds=self.lease_seconds)
        if run is None:
            return None

        try:
            task = self.tasks.get((run.task_type, run.task_version)) or self.tasks.get(run.task_type)
            if task is None or task.version != run.task_version:
                raise TaskError(f"Unsupported task definition: {run.task_type} v{run.task_version}")
            if run.step > len(task.steps):
                raise TaskError(f"Checkpoint {run.step} exceeds the task definition")

            while run.step < len(task.steps):
                data = task.steps[run.step](self.database, run)
                next_step = run.step + 1
                self.database.checkpoint(run, step=next_step, data=data)
                run = replace(run, step=next_step, data=data)
                if after_step is not None:
                    after_step(run, next_step)

            self.database.finish(run, task.result(run))
        except LeaseLost:
            return run.id
        except (psycopg.OperationalError, psycopg.InterfaceError):
            # A database outage can leave the outcome of a commit unknown.
            # Recover from the durable checkpoint when the lease expires.
            raise
        except Exception as exc:
            try:
                self.database.fail(run, f"{type(exc).__name__}: {exc}"[:1000])
            except LeaseLost:
                pass

        return run.id
