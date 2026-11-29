"""PostgreSQL task queue and durable checkpoints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


class LeaseLost(RuntimeError):
    """This worker no longer holds the run's active lease."""


@dataclass(frozen=True)
class Run:
    id: str
    task_type: str
    task_version: int
    input_data: dict[str, Any]
    step: int
    data: dict[str, Any]
    status: str
    output: dict[str, Any] | None
    error: str | None
    lease_token: UUID | None = None
    lease_seconds: int | None = None


class Database:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5)

    def initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext(current_schema()), "
                "hashtext('personal_agent.schema.v1'))"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS pa_task_runs (
                    id uuid PRIMARY KEY,
                    task_type text NOT NULL,
                    task_version integer NOT NULL CHECK (task_version > 0),
                    input_data jsonb NOT NULL,
                    step integer NOT NULL DEFAULT 0 CHECK (step >= 0),
                    data jsonb NOT NULL DEFAULT '{}'::jsonb,
                    status text NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
                    output jsonb,
                    error text,
                    lease_token uuid,
                    lease_expires_at timestamptz,
                    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    CHECK ((status = 'running') = (lease_token IS NOT NULL)),
                    CHECK ((status = 'running') = (lease_expires_at IS NOT NULL))
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS pa_task_runs_pending_idx
                ON pa_task_runs (created_at, id)
                WHERE status IN ('queued', 'running')
                """
            )

    def enqueue(
        self, task_type: str, input_data: dict[str, Any], *, task_version: int = 1
    ) -> str:
        run_id = uuid4()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO pa_task_runs (id, task_type, task_version, input_data)
                VALUES (%s, %s, %s, %s)
                """,
                (run_id, task_type, task_version, Jsonb(input_data)),
            )
        return str(run_id)

    def claim(self, *, lease_seconds: int = 60) -> Run | None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        with self._connect() as connection:
            row = connection.execute(
                """
                WITH next_run AS (
                    SELECT id FROM pa_task_runs
                    WHERE status = 'queued'
                       OR (status = 'running' AND lease_expires_at <= clock_timestamp())
                    ORDER BY created_at, id
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE pa_task_runs AS run
                SET status = 'running', lease_token = %s,
                    lease_expires_at = clock_timestamp() + %s * interval '1 second',
                    updated_at = clock_timestamp()
                FROM next_run
                WHERE run.id = next_run.id
                RETURNING run.*
                """,
                (uuid4(), lease_seconds),
            ).fetchone()
        return self._as_run(row, lease_seconds=lease_seconds) if row else None

    def checkpoint(self, run: Run, *, step: int, data: dict[str, Any]) -> None:
        if run.lease_seconds is None:
            raise LeaseLost(f"Run {run.id} was not claimed by this worker")
        with self._connect() as connection:
            self._lock_claim(connection, run)
            cursor = connection.execute(
                """
                UPDATE pa_task_runs
                SET step = %s, data = %s,
                    lease_expires_at = clock_timestamp() + %s * interval '1 second',
                    updated_at = clock_timestamp()
                WHERE id = %s AND step = %s
                """,
                (step, Jsonb(data), run.lease_seconds, UUID(run.id), step - 1),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Checkpoint for run {run.id} must advance by one step")

    def progress(self, run: Run, *, data: dict[str, Any]) -> None:
        """Persist work within the current step and renew its active lease."""
        if run.lease_seconds is None:
            raise LeaseLost(f"Run {run.id} was not claimed by this worker")
        with self._connect() as connection:
            self._lock_claim(connection, run)
            cursor = connection.execute(
                """
                UPDATE pa_task_runs
                SET data = %s,
                    lease_expires_at = clock_timestamp() + %s * interval '1 second',
                    updated_at = clock_timestamp()
                WHERE id = %s AND step = %s
                """,
                (Jsonb(data), run.lease_seconds, UUID(run.id), run.step),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Cannot save progress for stale step {run.step} of run {run.id}")

    def renew(self, run: Run) -> None:
        """Extend a still-active claim before a bounded external operation."""
        if run.lease_seconds is None:
            raise LeaseLost(f"Run {run.id} was not claimed by this worker")
        with self._connect() as connection:
            self._lock_claim(connection, run)
            connection.execute(
                """
                UPDATE pa_task_runs
                SET lease_expires_at = clock_timestamp() + %s * interval '1 second',
                    updated_at = clock_timestamp()
                WHERE id = %s
                """,
                (run.lease_seconds, UUID(run.id)),
            )

    def finish(self, run: Run, output: dict[str, Any]) -> None:
        self._settle(run, "succeeded", output=Jsonb(output), error=None)

    def fail(self, run: Run, message: str) -> None:
        self._settle(run, "failed", output=None, error=message)

    def _settle(
        self, run: Run, status: str, *, output: Jsonb | None, error: str | None
    ) -> None:
        with self._connect() as connection:
            self._lock_claim(connection, run)
            connection.execute(
                """
                UPDATE pa_task_runs
                SET status = %s, output = %s, error = %s, lease_token = NULL,
                    lease_expires_at = NULL, updated_at = clock_timestamp()
                WHERE id = %s
                """,
                (status, output, error, UUID(run.id)),
            )

    def get(self, run_id: str) -> Run | None:
        try:
            parsed_id = UUID(run_id)
        except ValueError:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM pa_task_runs WHERE id = %s", (parsed_id,)
            ).fetchone()
        return self._as_run(row) if row else None

    @staticmethod
    def _lock_claim(connection: psycopg.Connection, run: Run) -> None:
        row = connection.execute(
            """
            WITH locked_run AS MATERIALIZED (
                SELECT status, lease_token, lease_expires_at FROM pa_task_runs
                WHERE id = %s
                FOR UPDATE
            )
            SELECT 1 FROM locked_run
            WHERE status = 'running' AND lease_token = %s
              AND lease_expires_at > clock_timestamp()
            """,
            (UUID(run.id), run.lease_token),
        ).fetchone()
        if row is None:
            raise LeaseLost(f"Active lease for run {run.id} expired or belongs to another worker")

    @staticmethod
    def _as_run(row: dict[str, Any], *, lease_seconds: int | None = None) -> Run:
        return Run(
            id=str(row["id"]),
            task_type=row["task_type"],
            task_version=row["task_version"],
            input_data=row["input_data"],
            step=row["step"],
            data=row["data"],
            status=row["status"],
            output=row["output"],
            error=row["error"],
            lease_token=row["lease_token"] if lease_seconds is not None else None,
            lease_seconds=lease_seconds,
        )
