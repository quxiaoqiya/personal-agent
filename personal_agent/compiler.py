"""Compile an artifact goal into an ordered chain of registered capabilities."""

from __future__ import annotations

from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count
import re
from typing import Any, Callable, Collection, Mapping
from unicodedata import normalize


class CompileError(ValueError):
    """A goal or capability declaration cannot be compiled."""


@dataclass(frozen=True)
class Capability:
    name: str
    version: int
    inputs: tuple[str, ...]
    output: str
    invoke: Callable[[Mapping[str, Any]], Any]
    description: str = ""
    aliases: tuple[str, ...] = ()
    permissions: frozenset[str] = frozenset()
    cost: int = 1
    effect: str = "read_only"


_MAX_STATES = 4096
_OPERATION_ID = "__operation_id"


def _valid_name(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _names(values: Collection[str], label: str) -> frozenset[str]:
    if not isinstance(values, Collection) or isinstance(values, (str, bytes)):
        raise CompileError(f"{label} must be a collection of names")
    if any(not _valid_name(value) for value in values):
        raise CompileError(f"{label} must contain nonempty names without surrounding whitespace")
    return frozenset(values)


def _validate_catalog(catalog: Mapping[str, Capability]) -> tuple[Capability, ...]:
    if not isinstance(catalog, Mapping):
        raise CompileError("Capability catalog must be a mapping by capability name")
    for key, tool in catalog.items():
        if not isinstance(tool, Capability) or not _valid_name(key) or tool.name != key:
            raise CompileError(f"Invalid capability name or catalog entry: {key!r}")
        if not _valid_name(tool.output):
            raise CompileError(f"{key}: output must be a nonempty artifact name")
        if not isinstance(tool.inputs, tuple):
            raise CompileError(f"{key}: inputs must be a tuple of artifact names")
        inputs = _names(tool.inputs, f"{key} inputs")
        if len(inputs) != len(tool.inputs) or tool.output in inputs:
            raise CompileError(f"{key}: inputs must be distinct and cannot contain the output")
        if _OPERATION_ID in inputs or tool.output == _OPERATION_ID:
            raise CompileError(f"{key}: {_OPERATION_ID} is reserved for the runtime")
        if not isinstance(tool.permissions, frozenset):
            raise CompileError(f"{key}: permissions must be a frozenset")
        _names(tool.permissions, f"{key} permissions")
        if tool.effect not in ("read_only", "idempotent_write"):
            raise CompileError(f"{key}: effect must be read_only or idempotent_write")
        if tool.effect == "idempotent_write" and not tool.permissions:
            raise CompileError(f"{key}: writes must declare at least one required permission")
        if not isinstance(tool.aliases, tuple):
            raise CompileError(f"{key}: aliases must be a tuple of phrases")
        _names(tool.aliases, f"{key} aliases")
        if type(tool.version) is not int or tool.version < 1:
            raise CompileError(f"{key}: version must be a positive integer")
        if type(tool.cost) is not int or tool.cost < 1:
            raise CompileError(f"{key}: cost must be a positive integer")
        if not callable(tool.invoke) or not isinstance(tool.description, str):
            raise CompileError(f"{key}: expected a callable implementation and a text description")
    return tuple(catalog[key] for key in sorted(catalog))


def _normalise(text: str) -> str:
    return " ".join(normalize("NFKC", text).casefold().split())


def _matches_phrase(phrase: str, text: str) -> bool:
    # Whole words in English, substring matches in scripts such as Chinese.
    # Restrict word boundaries to ASCII so mixed input like 把CSV变成报告 works.
    left = r"(?<![a-z0-9_])" if re.match(r"[a-z0-9_]", phrase[0]) else ""
    right = r"(?![a-z0-9_])" if re.match(r"[a-z0-9_]", phrase[-1]) else ""
    return re.search(f"{left}{re.escape(phrase)}{right}", text) is not None


def resolve_target(catalog: Mapping[str, Capability], request: str) -> str:
    """Resolve a request using goal aliases supplied by the capability catalog."""
    if not isinstance(request, str) or not _normalise(request):
        raise CompileError("Request must contain a goal")
    text = _normalise(request)
    capabilities = _validate_catalog(catalog)
    matches = {
        tool.output for tool in capabilities
        if text == _normalise(tool.output)
        or any(_matches_phrase(_normalise(alias), text) for alias in tool.aliases)
    }
    if not matches:
        goals = ", ".join(sorted({tool.output for tool in capabilities})) or "none"
        raise CompileError(f"Request does not match a known goal. Available targets: {goals}")
    if len(matches) > 1:
        raise CompileError(f"Request matches multiple targets: {', '.join(sorted(matches))}")
    return next(iter(matches))


def compile_chain(
    catalog: Mapping[str, Capability],
    *,
    target: str,
    available: Collection[str],
    grants: Collection[str] = (),
) -> tuple[Capability, ...]:
    """Find the least-cost chain that produces target from the available artifacts."""
    if not _valid_name(target):
        raise CompileError("Target must be a nonempty artifact name")
    initial = _names(available, "Available artifacts")
    if target == _OPERATION_ID or _OPERATION_ID in initial:
        raise CompileError(f"{_OPERATION_ID} is reserved for the runtime")
    permissions = _names(grants, "Granted permissions")
    permitted = [tool for tool in _validate_catalog(catalog) if tool.permissions <= permissions]
    if target in initial:
        return ()

    reachable = set(initial)
    while True:
        outputs = {tool.output for tool in permitted if reachable.issuperset(tool.inputs)}
        if outputs <= reachable:
            break
        reachable.update(outputs)
    if target not in reachable:
        provided = ", ".join(sorted(initial)) or "none"
        raise CompileError(f"No permitted toolchain produces {target!r} from available artifacts: {provided}")

    usable = [tool for tool in permitted if tool.output not in initial and reachable.issuperset(tool.inputs)]
    needed = {target}
    while True:
        prerequisites = {name for tool in usable if tool.output in needed for name in tool.inputs}
        if prerequisites <= needed:
            break
        needed.update(prerequisites)
    relevant = [tool for tool in usable if tool.output in needed]

    # States describe artifacts already present. A multi-input tool becomes
    # available only after the chain has produced each of its prerequisites.
    tickets = count()
    queue = [(0, 0, next(tickets), initial, ())]
    best = {initial: (0, 0)}
    while queue:
        cost, size, _, artifacts, chain = heappop(queue)
        if (cost, size) != best[artifacts]:
            continue
        if target in artifacts:
            return chain
        for tool in relevant:
            if tool.output in artifacts or not artifacts.issuperset(tool.inputs):
                continue
            next_artifacts = artifacts | {tool.output}
            rank = (cost + tool.cost, size + 1)
            if next_artifacts in best and rank >= best[next_artifacts]:
                continue
            if next_artifacts not in best and len(best) >= _MAX_STATES:
                raise CompileError(f"Toolchain search for {target!r} reached its {_MAX_STATES}-state budget")
            best[next_artifacts] = rank
            heappush(queue, (*rank, next(tickets), next_artifacts, (*chain, tool)))
    raise CompileError(f"No permitted toolchain produces {target!r}")
