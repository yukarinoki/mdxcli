"""Human-readable output: the default when neither --json nor --table is given (SPEC.md §3.3).

Shows only what a person needs. click.echo drops the colors when stdout is not a terminal.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable

import click
import yaml

from . import ui
from .client import OFF_STATUSES

Data = dict[str, Any]


def style(text: str, **kw: Any) -> str:
    return text if ui.NO_COLOR or not text else click.style(text, **kw)


def dim(text: str) -> str:
    return style(text, dim=True)


def bold(text: str) -> str:
    return style(text, bold=True)


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - ui._display_width(text))


def ok(text: str) -> None:
    click.echo(f"{style('✔', fg='green', bold=True)} {text}")


def fields(pairs: Iterable[tuple[str, Any]]) -> None:
    """Aligned label/value lines. Empty values are left out."""
    shown = [(k, str(v)) for k, v in pairs if v not in (None, "", [])]
    width = max((len(k) for k, _ in shown), default=0)
    for k, v in shown:
        click.echo(f"  {dim(pad(k, width))}  {v}")


def rows(table: list[list[tuple[str, dict[str, Any]]]]) -> None:
    """Aligned rows of (text, style) cells."""
    if not table:
        return
    widths = [max(ui._display_width(r[i][0]) for r in table) for i in range(len(table[0]))]
    for r in table:
        line = "  ".join(style(text, **st) + " " * (w - ui._display_width(text)) for (text, st), w in zip(r, widths))
        click.echo(f"  {line}".rstrip())


# Operation names come from the API in Japanese. Unknown ones are shown as they are.
OPERATIONS = {
    "OVFエクスポート": "OVF Export",
    "仮想マシン起動": "Start",
    "仮想マシン強制停止": "Force Stop",
    "ゲストOSのシャットダウン": "Shutdown",
    "自動休止": "Auto Deallocate",
    "休止": "Deallocate",
    "デプロイ": "Deploy",
    "仮想マシン削除": "Delete",
    "DNATの編集": "Edit DNAT",
}


def operation(name: str | None) -> str:
    return OPERATIONS.get(name or "", name or "")


# ---- status -----------------------------------------------------------------


def _status(status: str | None) -> tuple[str, str, dict[str, Any]]:
    """(mark, label, style) of a VM status."""
    if status == "PowerON":
        return "●", "Running", {"fg": "green"}
    if status in OFF_STATUSES:
        return "○", "Stopped", {"dim": True}
    return "◌", status or "Unknown", {"fg": "yellow"}


# ---- auth / configure ----------------------------------------------------------


def _expires(d: Data) -> str | None:
    if not d["token_expires_at"]:
        return None
    left = d["token_remaining"]
    if left == "expired":
        return f"{d['token_expires_at']}  {style('expired', fg='red', bold=True)}"
    color = "yellow" if left.startswith("0h ") else "green"
    return f"{d['token_expires_at']}  {style(left.removeprefix('0h ') + ' left', fg=color)}"


def auth_status(d: Data) -> None:
    if d["valid"]:
        ok(style("Token is valid", fg="green", bold=True))
    else:
        click.echo(style("✘ Token is invalid or expired", fg="red", bold=True))
    fields([("Expires", _expires(d)), ("Saved", d["token_saved_at"]), ("Profile", d["profile"])])


def auth_refresh(d: Data) -> None:
    ok(style("Token refreshed", fg="green", bold=True))
    fields([("Expires", _expires(d))])
    if not d["saved"]:
        click.echo(dim("  Not saved, because the token comes from MDX_TOKEN."))


def token_refresh(d: Data) -> None:
    """One line on stderr after every command that used the API."""
    left = d["token_remaining"]
    suffix = "" if not left else " (expired)" if left == "expired" else f" ({left.removeprefix('0h ')} left)"
    if d["status"] == "failed":
        click.echo(f"{style('✘ Token refresh: failed' + suffix, fg='red', bold=True)}", err=True)
        click.echo(f"  {d['error']}", err=True)
    elif d["status"] == "refreshed":
        click.echo(style("✔ Token refresh: done" + suffix, fg="green"), err=True)
    else:
        click.echo(dim({"not_needed": "Token refresh: not needed", "disabled": "Token refresh: off"}[d["status"]] + suffix), err=True)


def configure_list(d: Data) -> None:
    fields([
        ("Profile", d["profile"]),
        ("User", d["user"]),
        ("Project", d["project"] or style("not set", fg="yellow")),
        ("Your VMs", f"names starting with {d['owner_prefix']}" if d["owner_prefix"] else None),
        ("Token", d["token"] or style("not set", fg="yellow")),
        ("Endpoint", d["endpoint"]),
        ("Files", d["mdx_home"]),
    ])


def configure_set(d: Data) -> None:
    ok("Token saved" if d["key"] == "token" else f"{d['key']} = {d['value']}")


def configure_get(d: Data) -> None:
    click.echo("" if d["value"] is None else d["value"])


# ---- lists ------------------------------------------------------------------------


def project_list(items: list[Data]) -> None:
    if not items:
        click.echo("You don't belong to any project.")
    for p in items:
        mark = style("  (default)", fg="green") if p["default"] else ""
        click.echo(f"{bold(p['name'])}{mark}")
        fields([("Organization", p["organization"]), ("ID", p["id"])])


def catalog_list(items: list[Data]) -> None:
    if not items:
        click.echo("No templates.")
    for c in items:
        click.echo(bold(c.get("name") or "?"))
        os_name = " ".join(x for x in (c.get("os_name"), c.get("os_version")) if x)
        fields([("OS", os_name), ("Template", c.get("template_name")), ("ID", c.get("uuid"))])


def audit_list(items: list[Data]) -> None:
    if not items:
        click.echo("No operations recorded yet.")
    colors = {"ok": {"fg": "green"}, "refused": {"fg": "yellow"}, "error": {"fg": "red"}}
    rows([[
        (e["ts"][:16].replace("T", " "), {"dim": True}),
        (e.get("result") or "", colors.get(e.get("result"), {"dim": True})),
        (e.get("command") or "", {}),
        (e.get("vm_name") or "", {"bold": True}),
        (e.get("reason") or "", {"dim": True}),
    ] for e in items])


# ---- vm -----------------------------------------------------------------------------


def _busy(tasks: list[Data], task_types: dict[str, str]) -> str:
    """The API also gives a progress, but it stays at 50 for long tasks, so it is not shown."""
    if not tasks:
        return ""
    names = sorted({operation(task_types[t["uuid"]]) for t in tasks if t.get("uuid") in task_types})
    return f"busy: {', '.join(names)}" if names else "busy"


def vm_list(d: Data, show_all: bool, filtered: bool, task_types: dict[str, str]) -> None:
    s, items = d["summary"], d["vms"]
    if not items:
        if filtered:
            click.echo("No VMs match.")
        elif show_all:
            click.echo("This project has no VMs.")
        else:
            click.echo("You have no VMs in this project.")
            click.echo(dim("  Everyone's VMs:      mdx vm list --all"))
            click.echo(dim("  Register your own:   mdx vm adopt <VM>"))
    names = Counter(v["name"] for v in items)
    table = []
    for v in sorted(items, key=lambda v: (v["status"] != "PowerON", v["status"] in OFF_STATUSES, v["name"])):
        mark, label, st = _status(v["status"])
        tasks = v["raw"].get("running_tasks") or []
        table.append([
            (mark, st),
            (v["name"], {"bold": v["status"] == "PowerON"}),
            (label, st),
            ("yours" if show_all and v["owner"] == "me" else "", {"fg": "cyan"}),
            (_busy(tasks, task_types), {"fg": "yellow"}),
            (v["id"] if names[v["name"]] > 1 else "", {"dim": True}),  # the name alone is ambiguous
        ])
    rows(table)
    click.echo()
    click.echo(f"Project  {style(str(s['project_running']), fg='green', bold=True)} of {s['project_total']} running")
    click.echo(f"Yours    {style(str(s['mine_running']), fg='green', bold=True)} of {s['mine_total']} running")


def vm_describe(d: Data) -> None:
    raw = d["raw"]
    mark, label, st = _status(d["status"])
    click.echo(f"{bold(d['name'])}  {style(f'{mark} {label}', **st)}")
    nets = d["service_networks"] or []
    gpu = d["gpu"] and f"{d['gpu']}{' (NVLink)' if raw.get('nvlink') else ''}"
    fields([
        ("Owner", {"me": style("you", fg="cyan"), "excluded": "not you (disowned)"}.get(d["owner"], "not registered as yours")),
        ("OS", d["os_type"]),
        ("CPU", d["cpu"]),
        ("Memory", d["memory"]),
        ("GPU", gpu or None),
        ("Pack", f"{d['pack_type']} x {d['pack_num']}" if d["pack_type"] else None),
        ("Disk", ", ".join(str(h.get("capacity")) for h in d["hard_disks"] or [])),
        ("Private IP", ", ".join(ip for n in nets for ip in n.get("ipv4_address") or [])),
        ("Global IP", ", ".join(n["global_ip"] for n in nets if n.get("global_ip"))),
        ("ID", d["id"]),
    ])


def vm_history(items: list[Data]) -> None:
    if not items:
        click.echo("No history.")
    marks = {"Completed": ("✔", {"fg": "green"}), "Failed": ("✘", {"fg": "red"}), "Running": ("…", {"fg": "yellow"})}
    table = []
    for h in items:
        status = h.get("status") or ""
        mark, st = marks.get(status, ("?", {}))
        table.append([
            (mark, st),
            ((h.get("start_datetime") or "")[:16], {"dim": True}),
            (operation(h.get("type")), {}),
            (h.get("user_name") or "", {"dim": True}),
            ("" if status == "Completed" else status, st),
        ])
    rows(table)


def vm_owner(d: Data) -> None:
    ok(f"{bold(d['name'])} is {'now registered as yours' if d['owner'] == 'me' else 'no longer treated as yours'}")


REQUESTED = {"start": "Start", "shutdown": "Shutdown", "stop": "Force stop", "reboot": "Reboot",
             "destroy": "Deletion", "deploy": "Creation", "clone": "Clone"}


def vm_action(d: Data) -> None:
    name, what = bold(d["name"]), REQUESTED[d["action"]]
    if d["changed"]:
        if d.get("status_after"):
            mark, label, st = _status(d["status_after"])
            ok(f"{what} finished: {name}  {style(f'{mark} {label}', **st)}")
        else:
            ok(f"{what} requested: {name}")
            if d["action"] != "destroy":
                click.echo(dim(f"  Check the status:  mdx vm describe {d['name']}"))
    elif d.get("status_after"):
        click.echo(f"{name} is already {_status(d['status_after'])[1].lower()}. Nothing to do.")
    elif d["dry_run"]:
        click.echo(f"{style('Dry run', fg='yellow', bold=True)}  {what} of {name} is allowed. Nothing was changed.")
        if "spec" in d:
            for line in yaml.safe_dump(d["spec"], allow_unicode=True, sort_keys=False).splitlines():
                click.echo(f"  {line}")
    # Otherwise the user said no, and "Aborted" has already been printed.
