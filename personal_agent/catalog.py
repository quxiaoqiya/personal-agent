"""Load explicitly configured local capability providers."""

from __future__ import annotations

from importlib import import_module
from typing import Iterable

from .compiler import Capability
from .runner import TaskError


def load_catalog(modules: Iterable[str] = ()) -> dict[str, Capability]:
    capabilities: list[Capability] = []
    for name in modules:
        try:
            exported = import_module(name).CAPABILITIES
        except (ImportError, AttributeError) as exc:
            raise TaskError(f"Tool module must be importable and export CAPABILITIES: {name}") from exc
        if not isinstance(exported, (list, tuple)):
            raise TaskError(f"Tool module must export a list or tuple of capabilities: {name}")
        capabilities.extend(exported)

    catalog = {}
    for capability in capabilities:
        if not isinstance(capability, Capability):
            raise TaskError("Tool catalogue entries must be Capability objects")
        if capability.name in catalog:
            raise TaskError(f"Tool names must be unique: {capability.name}")
        catalog[capability.name] = capability
    return catalog
