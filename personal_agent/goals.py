"""Compile a user goal and checkpoint each capability result in its task run."""

from __future__ import annotations

import json
from typing import Any, Collection, Mapping

from .compiler import Capability, CompileError, compile_chain, resolve_target
from .runner import TaskError
from .store import Database, Run


TASK_TYPE = "toolchain_goal"
OPERATION_ID = "__operation_id"


def _json_value(value: Any, label: str) -> Any:
    try:
        # Use the same value before and after a PostgreSQL checkpoint, even if
        # the caller supplied a JSON-encodable Python tuple or dict subclass.
        return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError) as error:
        raise TaskError(f"{label} must be valid JSON: {error}") from error


def _grants(values: Collection[str]) -> frozenset[str]:
    if not isinstance(values, (list, tuple, set, frozenset)) or any(
        not isinstance(value, str) or not value or value != value.strip() for value in values
    ):
        raise TaskError("Tool permissions must be explicit nonempty names")
    return frozenset(values)


def goal_input(
    inputs: dict, *, target: str | None = None, request: str | None = None, grants: Collection[str] = (),
) -> dict:
    if not isinstance(inputs, dict) or any(
        not isinstance(name, str) or not name or name != name.strip() for name in inputs
    ):
        raise TaskError("Goal inputs must be a JSON object keyed by artifact type")
    if OPERATION_ID in inputs:
        raise TaskError(f"{OPERATION_ID} is reserved for the worker")
    if target is not None and (not isinstance(target, str) or not target.strip()):
        raise TaskError("Target must name a nonempty artifact type")
    if request is not None and (not isinstance(request, str) or not request.strip()):
        raise TaskError("Request must be nonempty text")
    if target is None and request is None:
        raise TaskError("Supply either a target artifact type or a request")
    return {
        "inputs": _json_value(inputs, "Goal inputs"),
        "target": target.strip() if target is not None else None,
        "request": request.strip() if request is not None else None,
        "grants": sorted(_grants(grants)),
    }


def _manifest(capability: Capability) -> dict:
    return {
        "name": capability.name,
        "version": capability.version,
        "inputs": list(capability.inputs),
        "output": capability.output,
        "permissions": sorted(capability.permissions),
        "cost": capability.cost,
        "effect": capability.effect,
    }


class GoalTask:
    version = 1

    def __init__(self, catalog: Mapping[str, Capability], *, grants: Collection[str] = ()):
        self.catalog = catalog
        self.grants = _grants(grants)
        self.steps = (self._plan, self._execute)

    def _plan(self, database: Database, run: Run) -> dict:
        payload = goal_input(**run.input_data)
        artifacts = payload["inputs"]
        try:
            target = payload["target"] or resolve_target(self.catalog, payload["request"])
            capabilities = compile_chain(
                self.catalog, target=target, available=artifacts,
                grants=self.grants.intersection(payload["grants"]),
            )
        except CompileError as error:
            raise TaskError(str(error)) from error
        return {
            "target": target, "plan": [_manifest(capability) for capability in capabilities],
            "root_artifacts": sorted(artifacts), "artifacts": artifacts, "completed": 0,
        }

    def _execute(self, database: Database, run: Run) -> dict:
        data = {**run.data, "artifacts": dict(run.data["artifacts"])}
        plan = data["plan"]
        completed = data["completed"]
        if type(completed) is not int or not 0 <= completed <= len(plan):
            raise TaskError("Invalid toolchain progress in the task checkpoint")
        self._require_grants(run)

        for index, step in enumerate(plan[completed:], start=completed):
            capability = self.catalog.get(step["name"])
            if capability is None or _manifest(capability) != step:
                raise TaskError(f"Compiled tool {step['name']} v{step['version']} is no longer available as planned")
            artifacts = data["artifacts"]
            missing = set(capability.inputs) - artifacts.keys()
            if missing:
                raise TaskError(f"Tool {capability.name} is missing artifacts: {', '.join(sorted(missing))}")
            if capability.output in artifacts:
                raise TaskError(f"Tool {capability.name} would overwrite an existing artifact")

            # A trusted adapter gets only its declared input artifacts. Copy
            # nested values so adapter mutations cannot overwrite earlier work.
            arguments = _json_value({kind: artifacts[kind] for kind in capability.inputs}, "Tool inputs")
            if capability.effect == "idempotent_write" and capability.permissions:
                # Connectors must use this key when a write may have completed
                # externally without the worker checkpointing its result.
                arguments[OPERATION_ID] = f"{run.id}:{index}"
            elif capability.effect != "read_only":
                raise TaskError(f"Tool {capability.name} does not declare a supported effect and permission")
            database.renew(run)
            output = _json_value(capability.invoke(arguments), f"Output from {capability.name}")
            artifacts[capability.output] = output
            data["completed"] += 1
            database.progress(run, data=data)
        return data

    def result(self, run: Run) -> dict:
        data = run.data
        self._require_grants(run)
        target = data["target"]
        if target not in data["artifacts"] or data["completed"] != len(data["plan"]):
            raise TaskError(f"Compiled toolchain did not produce {target}")
        return {"target": target, "plan": data["plan"], "value": data["artifacts"][target]}

    def _require_grants(self, run: Run) -> None:
        grants = self.grants.intersection(_grants(run.input_data.get("grants", ())))
        revoked = {scope for step in run.data["plan"] for scope in step["permissions"]} - grants
        if revoked:
            raise TaskError(f"Compiled toolchain requires unavailable permissions: {', '.join(sorted(revoked))}")
