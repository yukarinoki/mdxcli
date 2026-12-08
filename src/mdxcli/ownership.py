"""Local ownership registry and owner classification (SPEC.md §4)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from . import config

ME = "me"
UNKNOWN = "unknown"
EXCLUDED = "excluded"


@dataclass
class Owner:
    owner: str  # me | unknown | excluded
    source: str | None  # registry | prefix | None

    @property
    def is_mine(self) -> bool:
        return self.owner == ME


def _path():
    return config.mdx_home() / "owned.json"


def _load() -> dict[str, Any]:
    path = _path()
    if not path.exists():
        return {"version": 1, "projects": {}}
    return json.loads(path.read_text())


def _project(doc: dict[str, Any], project: str) -> dict[str, Any]:
    proj = doc.setdefault("projects", {}).setdefault(project, {})
    proj.setdefault("owned", {})
    proj.setdefault("excluded", {})
    proj.setdefault("aliases", {})  # your own name -> VM ID
    proj.setdefault("pending", {})  # name -> entry, for deploys whose UUID is not known yet
    return proj


def _drop_alias(p: dict[str, Any], vm_id: str) -> None:
    p["aliases"] = {a: i for a, i in p["aliases"].items() if i != vm_id}


class Registry:
    def __init__(self, project: str):
        self.project = project
        self._doc = _load()

    @property
    def data(self) -> dict[str, Any]:
        return _project(self._doc, self.project)

    def classify(self, vm_id: str, name: str, prefix: str) -> Owner:
        if vm_id in self.data["excluded"]:
            return Owner(EXCLUDED, None)
        if vm_id in self.data["owned"]:
            return Owner(ME, "registry")
        if prefix and name.startswith(prefix):
            return Owner(ME, "prefix")
        return Owner(UNKNOWN, None)

    # All writes re-read the file under the lock so concurrent runs don't lose entries.
    def _mutate(self, fn) -> None:
        with config.locked():
            doc = _load()
            fn(_project(doc, self.project))
            config.atomic_write(_path(), (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode())
            self._doc = doc

    def add(self, vm_id: str, name: str, source: str) -> None:
        def fn(p):
            p["excluded"].pop(vm_id, None)
            p["pending"].pop(name, None)
            p["owned"][vm_id] = {"name": name, "source": source, "added_at": config.now_iso()}

        self._mutate(fn)

    def exclude(self, vm_id: str, name: str) -> None:
        def fn(p):
            p["owned"].pop(vm_id, None)
            _drop_alias(p, vm_id)
            p["excluded"][vm_id] = {"name": name, "added_at": config.now_iso()}

        self._mutate(fn)

    def forget(self, vm_id: str) -> None:
        def fn(p):
            p["owned"].pop(vm_id, None)
            p["excluded"].pop(vm_id, None)
            _drop_alias(p, vm_id)

        self._mutate(fn)

    def alias_of(self, vm_id: str | None) -> str | None:
        return next((a for a, i in self.data["aliases"].items() if i == vm_id), None)

    def set_alias(self, vm_id: str, alias: str | None) -> None:
        """One alias per VM. None removes it."""
        def fn(p):
            _drop_alias(p, vm_id)
            if alias:
                p["aliases"][alias] = vm_id

        self._mutate(fn)

    def add_pending(self, name: str, source: str) -> None:
        def fn(p):
            p["pending"][name] = {"source": source, "added_at": config.now_iso()}

        self._mutate(fn)

    def resolve_pending(self, vms: list[dict[str, Any]]) -> None:
        """Turn pending (name-only) entries into UUID entries once the VM shows up in a list."""
        pending = self.data["pending"]
        if not pending:
            return
        matches = {}
        for name in pending:
            found = [v for v in vms if v["name"] == name]
            if len(found) == 1:
                matches[name] = found[0]["id"]
        if not matches:
            return

        def fn(p):
            for name, vm_id in matches.items():
                entry = p["pending"].pop(name, None)
                if entry and vm_id not in p["excluded"]:
                    p["owned"][vm_id] = {"name": name, "source": entry["source"], "added_at": entry["added_at"]}

        self._mutate(fn)
