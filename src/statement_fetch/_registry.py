"""Lazy, duplicate-rejecting plugin registry backed by `importlib.metadata.entry_points`."""
from __future__ import annotations

import importlib.metadata
import inspect
from typing import Any

from ._contracts import (
    PROVIDER_ENTRY_POINT_GROUP,
    SINK_ENTRY_POINT_GROUP,
    DuplicatePluginError,
    Provider,
    Sink,
)


def _instantiate_plugin(loaded: Any) -> Any:
    """Instantiate a loaded entry point when it is a class or zero-arg factory."""
    if inspect.isclass(loaded):
        return loaded()
    if callable(loaded) and not (hasattr(loaded, "spec") or hasattr(loaded, "deliver")):
        return loaded()
    return loaded


def _target_qualname(obj: Any) -> str:
    if inspect.isfunction(obj) or inspect.isclass(obj):
        return f"{obj.__module__}:{obj.__qualname__}"
    cls = type(obj)
    return f"{cls.__module__}:{cls.__qualname__}"


class PluginRegistry:
    """Lazy, duplicate-rejecting registry for providers and sinks."""

    def __init__(self) -> None:
        self._providers: dict[str, Provider] = {}
        self._sinks: dict[str, Sink] = {}
        self._provider_eps: dict[str, Any] = {}
        self._sink_eps: dict[str, Any] = {}
        self._discovered = False

    def register_provider(self, provider: Provider) -> None:
        if not isinstance(provider, Provider):
            raise TypeError(f"Object does not implement Provider protocol: {provider!r}")
        pid = provider.spec.id.strip().lower()
        if pid in self._providers or pid in self._provider_eps:
            raise DuplicatePluginError(f"Duplicate provider id registered: {pid!r}")
        self._providers[pid] = provider

    def register_sink(self, sink: Sink) -> None:
        if not isinstance(sink, Sink):
            raise TypeError(f"Object does not implement Sink protocol: {sink!r}")
        sid = sink.id.strip().lower()
        if sid in self._sinks or sid in self._sink_eps:
            raise DuplicatePluginError(f"Duplicate sink id registered: {sid!r}")
        self._sinks[sid] = sink

    def discover_entry_points(self) -> None:
        """Index installed entry points lazily; raise `DuplicatePluginError` on conflicts."""
        if self._discovered:
            return
        new_provider_eps: dict[str, Any] = dict(self._provider_eps)
        new_sink_eps: dict[str, Any] = dict(self._sink_eps)

        for ep in importlib.metadata.entry_points(group=PROVIDER_ENTRY_POINT_GROUP):
            name = (ep.name or "").strip().lower()
            if name in new_provider_eps:
                if getattr(new_provider_eps[name], "value", None) == getattr(ep, "value", None):
                    continue
                raise DuplicatePluginError(f"Duplicate provider entry point: {name!r}")
            if name in self._providers:
                if _target_qualname(self._providers[name]) == getattr(ep, "value", None):
                    continue
                raise DuplicatePluginError(f"Provider entry point {name!r} conflicts with registered built-in")
            new_provider_eps[name] = ep

        for ep in importlib.metadata.entry_points(group=SINK_ENTRY_POINT_GROUP):
            name = (ep.name or "").strip().lower()
            if name in new_sink_eps:
                if getattr(new_sink_eps[name], "value", None) == getattr(ep, "value", None):
                    continue
                raise DuplicatePluginError(f"Duplicate sink entry point: {name!r}")
            if name in self._sinks:
                if _target_qualname(self._sinks[name]) == getattr(ep, "value", None):
                    continue
                raise DuplicatePluginError(f"Sink entry point {name!r} conflicts with registered built-in")
            new_sink_eps[name] = ep

        self._provider_eps = new_provider_eps
        self._sink_eps = new_sink_eps
        self._discovered = True

    def get_provider(self, provider_id: str) -> Provider:
        self.discover_entry_points()
        key = (provider_id or "").strip().lower()
        if key in self._providers:
            return self._providers[key]
        if key in self._provider_eps:
            inst = _instantiate_plugin(self._provider_eps[key].load())
            if not isinstance(inst, Provider):
                raise TypeError(f"Entry point {key!r} did not load a Provider instance: {inst!r}")
            if inst.spec.id.strip().lower() != key:
                raise ValueError(f"Entry point {key!r} loaded provider with mismatched id {inst.spec.id!r}")
            self._providers[key] = inst
            return inst
        available = ", ".join(sorted(set(self._providers) | set(self._provider_eps)))
        raise ValueError(f"Unknown provider {provider_id!r}. Available: {available or '(none)'}")

    def get_sink(self, sink_id: str) -> Sink:
        self.discover_entry_points()
        key = (sink_id or "").strip().lower()
        if key in self._sinks:
            return self._sinks[key]
        if key in self._sink_eps:
            inst = _instantiate_plugin(self._sink_eps[key].load())
            if not isinstance(inst, Sink):
                raise TypeError(f"Entry point {key!r} did not load a Sink instance: {inst!r}")
            if inst.id.strip().lower() != key:
                raise ValueError(f"Entry point {key!r} loaded sink with mismatched id {inst.id!r}")
            self._sinks[key] = inst
            return inst
        available = ", ".join(sorted(set(self._sinks) | set(self._sink_eps)))
        raise ValueError(f"Unknown sink {sink_id!r}. Available: {available or '(none)'}")

    def list_provider_ids(self) -> list[str]:
        self.discover_entry_points()
        return sorted(set(self._providers) | set(self._provider_eps))

    def list_sink_ids(self) -> list[str]:
        self.discover_entry_points()
        return sorted(set(self._sinks) | set(self._sink_eps))
