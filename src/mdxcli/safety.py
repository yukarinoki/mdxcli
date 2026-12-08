"""Every state-changing VM operation goes through guarded_action() (SPEC.md §5, §8).

Order: ownership -> safety checks -> confirmation -> audit -> API call.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import click

from . import audit, ui
from .client import OFF_STATUSES, MdxClient
from .errors import MdxError, NeedsHuman, SafetyRefused
from .pretty import operation

W = "W"  # change: start/shutdown/stop/reboot
D = "D"  # delete: destroy

NOT_MINE_FLAG = "--i-know-this-is-not-mine"


@dataclass
class Context:
    client: MdxClient
    profile: str
    project: str | None
    user: str


def _history_lines(ctx: Context, vm_id: str) -> list[str]:
    try:
        items = ctx.client.vm_history(vm_id, limit=3)[:3]
    except MdxError:
        return ["  (history unavailable)"]
    if not items:
        return ["  (no history)"]
    emails = ctx.client.emails(ctx.project)
    out = []
    for h in items:
        line = f"  {str(h.get('start_datetime') or '?')[:16]}  {operation(h.get('type')) or '?'}"
        who = h.get("user_name")
        by = f"  by {emails.get(who, who)}" if who else ""
        if len(line + by) <= ui.WIDTH - 4:
            out.append(line + by)
        else:  # keep long addresses inside the box
            out += [line, "  " + by]
    return out


def _vm_header(box: ui.Box, vm: dict[str, Any]) -> None:
    short = (vm["id"] or "")[:8]
    box.line(f"VM:     {vm['name']} ({short}...)" + (f"  alias: {vm['alias']}" if vm.get("alias") else ""))
    src = f" ({vm['owner_source']})" if vm.get("owner_source") else ""
    box.line(f"Status: {vm['status']}    Owner: {vm['owner']}{src}")


def _confirm_mine(level: str, action: str, vm: dict[str, Any], warning: list[str]) -> bool:
    if level == D:
        box = ui.Box("DELETE VM", color="red")
        _vm_header(box, vm)
        box.line()
        box.line("The VM and all of its virtual disks will be deleted.")
        box.line("This cannot be undone.")
        box.line()
        typed = box.ask("Type the VM name to confirm:")
        box.close()
        return typed == vm["name"]
    box = ui.Box("Confirm", color="yellow")
    _vm_header(box, vm)
    box.line()
    box.line(f"Action: {action}")
    for w in warning:
        box.line(w)
    box.close()
    return click.confirm("Continue?", default=False, err=True)


def _confirm_not_mine(ctx: Context, level: str, action: str, vm: dict[str, Any], warning: list[str]) -> tuple[bool, str | None]:
    if level == D:
        box = ui.Box("DANGER: DELETING SOMEONE ELSE'S VM", color="red", bold=True)
    else:
        box = ui.Box("WARNING: NOT YOUR VM", color="red")
    _vm_header(box, vm)
    box.line("Last operations (from history):")
    for h in _history_lines(ctx, vm["id"]):
        box.line(h)
    box.line()
    if level == D:
        box.line("!! This VM is NOT yours.", color="red", bold=True)
        box.line("!! The VM and ALL of its data will be permanently deleted.", color="red", bold=True)
        box.line("!! This cannot be undone.", color="red", bold=True)
    else:
        box.line(f"Action: {action}")
        box.line("This VM is not registered as yours. It may belong to")
        box.line("another lab member. Make sure the owner agrees.")
        for w in warning:
            box.line(w)
    box.line()
    typed = box.ask("Type the VM name to confirm:")
    if typed != vm["name"]:
        box.close()
        return False, None
    reason = ""
    while not reason.strip():
        reason = box.ask("Reason (recorded in the audit log):")
    if level == D:
        if box.ask('Type "delete" to proceed:') != "delete":
            box.close()
            return False, reason
    box.close()
    return True, reason.strip()


def guarded_action(
    ctx: Context,
    *,
    level: str,
    action: str,
    vm: dict[str, Any],
    run: Callable[[], Any],
    dry_run: bool = False,
    yes: bool = False,
    not_mine: bool = False,
    warning: list[str] | None = None,
) -> dict[str, Any]:
    warning = warning or []
    mine = vm["owner"] == "me"
    base = {
        "user": ctx.user,
        "profile": ctx.profile,
        "project": ctx.project,
        "command": f"vm {action}",
        "vm_id": vm["id"],
        "vm_name": vm["name"],
        "owner": vm["owner"],
        "owner_source": vm.get("owner_source"),
        "dry_run": dry_run,
        "forced_not_mine": bool(not_mine and not mine),
    }

    def refuse(err: MdxError, result: str = "refused") -> None:
        audit.record(**base, reason=None, result=result, exit_code=err.exit_code, error=err.message)
        raise err

    # --- safety checks (also enforced in dry-run) ---
    if level == D and vm["status"] not in OFF_STATUSES:
        refuse(SafetyRefused(
            f"VM '{vm['name']}' is {vm['status']}. Shut it down first: mdx vm shutdown {vm['id']}",
            {"status": vm["status"]},
        ))
    if not mine and not not_mine:
        refuse(SafetyRefused(
            f"VM '{vm['name']}' is not yours (owner: {vm['owner']}). "
            f"A human can operate it from a terminal with {NOT_MINE_FLAG}.",
            {"owner": vm["owner"]},
        ))

    if level == D:
        # A stopped VM can still be busy, e.g. with an OVF export.
        running = [h.get("type") for h in ctx.client.vm_history(vm["id"], limit=100) if h.get("status") == "Running"]
        if running:
            refuse(SafetyRefused(
                f"VM '{vm['name']}' has running tasks ({', '.join(map(str, running))}). Wait for them to finish.",
                {"running_tasks": running},
            ))

    needs_prompt = (not mine) or level == D or not yes
    if dry_run:
        audit.record(**base, reason=None, result="dry_run", exit_code=0)
        return {"id": vm["id"], "name": vm["name"], "action": action, "changed": False, "dry_run": True,
                "owner": vm["owner"], "status_before": vm["status"], "would_require_confirmation": needs_prompt}

    # --- confirmation ---
    reason = None
    if needs_prompt:
        if not ui.is_interactive():
            hint = "" if (not mine or level == D) else " (or pass --yes for your own VM)"
            refuse(NeedsHuman(f"Confirmation by a human at a terminal is required{hint}."), result="refused")
        if mine:
            ok = _confirm_mine(level, action, vm, warning)
        else:
            ok, reason = _confirm_not_mine(ctx, level, action, vm, warning)
        if not ok:
            audit.record(**base, reason=reason, result="aborted", exit_code=0)
            ui.echo("Aborted. Nothing was changed.")
            return {"id": vm["id"], "name": vm["name"], "action": action, "changed": False, "dry_run": False, "aborted": True}

    # --- execute ---
    try:
        resp = run()
    except MdxError as err:
        audit.record(**base, reason=reason, result="error", exit_code=err.exit_code, error=err.message)
        raise
    audit.record(**base, reason=reason, result="ok", exit_code=0)
    return {"id": vm["id"], "name": vm["name"], "action": action, "changed": True, "dry_run": False,
            "status_before": vm["status"], "status_after": None, "response": resp}
