"""VM normalization, lookup by name/UUID, and status polling."""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from typing import Any, Callable

from . import config
from .client import MdxClient
from .errors import MdxError, NotFoundError, UsageError, WaitTimeout
from .ownership import Registry

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
POLL_INTERVAL = 5.0


def normalize(item: dict[str, Any]) -> dict[str, Any]:
    """Map an API VM record to {id, name, status, raw}. Field names are not documented, so be lenient."""
    vm_id = item.get("uuid") or item.get("vm_id") or item.get("id")
    status = item.get("status") or item.get("power_state") or item.get("state")
    return {"id": str(vm_id) if vm_id is not None else None, "name": item.get("name") or "", "status": status, "raw": item}


def annotate(vm: dict[str, Any], registry: Registry, prefix: str) -> dict[str, Any]:
    owner = registry.classify(vm["id"], vm["name"], prefix)
    return {"id": vm["id"], "name": vm["name"], "status": vm["status"], "owner": owner.owner, "owner_source": owner.source,
            "alias": registry.alias_of(vm["id"]), "raw": vm["raw"]}


def _names_path():
    return config.mdx_home() / "vm_names.json"


def read_names(project: str | None) -> dict[str, Any] | None:
    """The VMs seen last time, for Tab completion only: {at, vms: [{id, name}]}."""
    try:
        return json.loads(_names_path().read_text())[project]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_names(project: str, vms: list[dict[str, Any]]) -> None:
    """Only the last project is kept. Losing this file does no harm, so errors are ignored."""
    doc = {project: {"at": time.time(), "vms": [{"id": v["id"], "name": v["name"]} for v in vms]}}
    try:
        config.atomic_write(_names_path(), json.dumps(doc, ensure_ascii=False).encode(), mode=0o600)
    except OSError:
        pass


def list_vms(client: MdxClient, project: str, registry: Registry, prefix: str) -> list[dict[str, Any]]:
    vms = [normalize(v) for v in client.vm_list(project)]
    # If the list endpoint doesn't carry a status, fetch it per VM.
    for vm in vms:
        if vm["status"] is None and vm["id"]:
            vm["status"] = normalize(client.vm_get(vm["id"]))["status"]
    _save_names(project, vms)
    registry.resolve_pending(vms)
    return [annotate(v, registry, prefix) for v in vms]


def summarize(vms: list[dict[str, Any]]) -> dict[str, Any]:
    mine = [v for v in vms if v["owner"] == "me"]
    return {
        "project_total": len(vms),
        "project_running": sum(1 for v in vms if v["status"] == "PowerON"),
        "mine_total": len(mine),
        "mine_running": sum(1 for v in mine if v["status"] == "PowerON"),
        "by_status": dict(Counter(str(v["status"]) for v in vms)),
    }


def resolve(client: MdxClient, project: str | None, ref: str, registry: Registry, prefix: str) -> dict[str, Any]:
    """Find one VM by UUID, exact name or alias. Never guesses when a name is ambiguous."""
    if UUID_RE.match(ref):
        vm = normalize(client.vm_get(ref))
        vm["id"] = vm["id"] or ref
        return annotate(vm, registry, prefix)
    if not project:
        raise UsageError("No project set. Use --project or run: mdx configure")
    found = [v for v in list_vms(client, project, registry, prefix) if ref in (v["name"], v["alias"])]
    if not found:
        raise NotFoundError(f"No VM named '{ref}' in project {project}")
    if len(found) > 1:
        raise UsageError(
            f"VM name '{ref}' is ambiguous ({len(found)} VMs). Specify the UUID.",
            {"candidates": [{k: v[k] for k in ("id", "name", "status", "owner")} for v in found]},
        )
    return found[0]


def current_status(client: MdxClient, vm_id: str) -> str | None:
    return normalize(client.vm_get(vm_id))["status"]


def tools_running(detail: dict[str, Any]) -> bool:
    """VMware Tools runs inside the VM, so this also tells whether its OS is up."""
    return "実行されています" in ((detail.get("vmware_tools") or {}).get("status") or "")


def percent(tasks: list[dict[str, Any]]) -> str | None:
    """Progress of the first running task, as the portal shows it."""
    return next((f"{t['progress']}%" for t in tasks if t.get("status", "Running") == "Running" and t.get("progress") is not None), None)


def task_percent(client: MdxClient, vm_id: str) -> str | None:
    try:
        return percent(client.vm_history(vm_id, limit=3))
    except MdxError:
        return None


def wait_for(client: MdxClient, vm_id: str, targets: tuple[str, ...], timeout: float, require_change_from: str | None = None,
             on_poll: Callable[[], None] | None = None) -> str:
    """Poll until the VM reaches one of targets. With require_change_from, first wait to leave that status (reboot)."""
    deadline = time.monotonic() + timeout
    left_initial = require_change_from is None
    while True:
        status = current_status(client, vm_id)
        if not left_initial and status != require_change_from:
            left_initial = True
        if left_initial and status in targets:
            return status
        if time.monotonic() >= deadline:
            raise WaitTimeout(f"Timed out waiting for {' or '.join(targets)} (current: {status})", {"status": status})
        if on_poll:
            on_poll()
        time.sleep(POLL_INTERVAL)
