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
    """Aligned rows of (text, style) cells. Columns that are empty in every row are left out."""
    if not table:
        return
    used = [i for i in range(len(table[0])) if any(r[i][0] for r in table)]
    table = [[r[i] for i in used] for r in table]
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
    "ゲストOSの再起動": "Reboot",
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
    if status == "PowerOFF":
        return "◐", "Stopped", {"fg": "yellow"}  # still holds its CPUs and GPUs
    if status == "Deallocated":
        return "○", "Deallocated", {"dim": True}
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


def refresh_failed(d: Data) -> None:
    left = d["token_remaining"]
    suffix = "" if not left else " (expired)" if left == "expired" else f" ({left.removeprefix('0h ')} left)"
    click.echo(style("✘ Token refresh: failed" + suffix, fg="red", bold=True), err=True)
    click.echo(f"  {d['error']}", err=True)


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


def project_users(items: list[Data]) -> None:
    rows([[
        (u["email"] or "", {}),
        (u["id"] or "", {"dim": True}),
        (", ".join(k for k in ("admin", "locked") if u[k]), {"fg": "cyan"}),
    ] for u in items])
    click.echo(f"\n{len(items)} users")


def _time_left(d: Data) -> str | None:
    if d["hours_left"] is None:
        return None
    days, hours = divmod(int(d["hours_left"]), 24)
    left = f"{days} days {hours} hours" if days else f"{hours} hours"
    color = "red" if days < 3 else "yellow" if days < 14 else "green"
    why = "then the rest expires" if d["expires_unused"] else "at the current rate"
    return f"{style('about ' + left, fg=color, bold=True)}, until {d['runs_out_at']} ({why})"


def _rate(d: Data) -> str | None:
    r = d["rate"]
    if not r:
        return None
    parts = []
    for kind in ("gpu", "cpu"):
        packs = r[kind]["running_packs"] + r[kind]["reserved_packs"]
        if packs:
            parts.append(f"{kind.upper()} {packs:g} packs: {r[kind]['per_hour']:,.2f}")
    parts.append(f"disk {r['disk']['allocated_gb']:,.0f} GB: {r['disk']['per_hour']:,.2f}")
    return f"{r['per_hour']:,.2f} points/hour  {dim('(' + ', '.join(parts) + ')')}"


def project_points(d: Data, show_all: bool) -> None:
    if d["remaining"]:
        left = style(f"{d['remaining']:,.2f}", fg="green", bold=True)
        fields([("Remaining", f"{left} of {d['purchased']:,.0f} points"),
                ("Time left", _time_left(d)),
                ("Using now", _rate(d)),
                ("Expires", ", ".join(sorted({p["expires_at"][:10] for p in d["points"] if p["usable"]}))),
                ("Updated", d["updated_at"])])
    else:
        click.echo(style("✘ No usable points left", fg="red", bold=True))
        fields([("Updated", d["updated_at"])])
    if show_all or len(d["points"]) > 1:
        click.echo()
        rows([[
            (p["id"], {}),
            (f"{p['remaining']:,.2f} of {p['purchased']:,.2f} left", {} if p["usable"] else {"dim": True}),
            (f"expires {p['expires_at'][:10]}", {"dim": True}),
        ] for p in d["points"]])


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
    for v in sorted(items, key=lambda v: (v["status"] != "PowerON", v["status"] in OFF_STATUSES, v["status"] == "Deallocated", v["name"])):
        mark, label, st = _status(v["status"])
        tasks = v["raw"].get("running_tasks") or []
        table.append([
            (mark, st),
            (v["name"], {"bold": v["status"] == "PowerON"}),
            (v["alias"] or "", {"fg": "magenta"}),
            (label, st),
            ("yours" if show_all and v["owner"] == "me" else "", {"fg": "cyan"}),
            (_busy(tasks, task_types), {"fg": "yellow"}),
            (v["id"] if names[v["name"]] > 1 else "", {"dim": True}),  # the name alone is ambiguous
        ])
    rows(table)
    click.echo()
    off = [f"{s['by_status'][k]} {_status(k)[1].lower()}" for k in OFF_STATUSES if s["by_status"].get(k)]
    click.echo(f"Project  {style(str(s['project_running']), fg='green', bold=True)} of {s['project_total']} running" + (dim(f"  ({', '.join(off)})") if off else ""))
    click.echo(f"Yours    {style(str(s['mine_running']), fg='green', bold=True)} of {s['mine_total']} running")


def _private_ips(nets: list[Data]) -> str:
    """Right after boot the API returns a "please wait" sentence in place of the address."""
    ips = [ip for n in nets for ip in n.get("ipv4_address") or []]
    real = [ip for ip in ips if ip[:1].isdigit()]
    if ips and not real:
        return style("being assigned (about 2 min)", fg="yellow")
    return ", ".join(real)


def _who(h: Data | None, with_type: bool = False) -> str | None:
    if not h:
        return None
    what = f"{operation(h['type'])} by " if with_type else ""
    return f"{what}{h['email'] or h['user']}  {dim((h['at'] or '')[:16])}"


def vm_describe(d: Data) -> None:
    raw = d["raw"]
    mark, label, st = _status(d["status"])
    click.echo(f"{bold(d['name'])}  {style(f'{mark} {label}', **st)}")
    nets = d["service_networks"] or []
    gpu = d["gpu"] and f"{d['gpu']}{' (NVLink)' if raw.get('nvlink') else ''}"
    fields([
        ("Owner", {"me": style("you", fg="cyan"), "excluded": "not you (disowned)"}.get(d["owner"], "not registered as yours")),
        ("Alias", style(d["alias"], fg="magenta") if d["alias"] else None),
        ("Created by", _who(d["created_by"])),
        ("Last operation", _who(d["last_operation"], with_type=True)),
        ("OS", d["os_type"]),
        ("CPU", d["cpu"]),
        ("Memory", d["memory"]),
        ("GPU", gpu or None),
        ("Pack", f"{d['pack_type']} x {d['pack_num']}" if d["pack_type"] else None),
        ("Disk", ", ".join(str(h.get("capacity")) for h in d["hard_disks"] or [])),
        ("Private IP", _private_ips(nets)),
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
            (h.get("user_email") or h.get("user_name") or "", {"dim": True}),
            ("" if status == "Completed" else status, st),
        ])
    rows(table)


def vm_owner(d: Data) -> None:
    ok(f"{bold(d['name'])} is {'now registered as yours' if d['owner'] == 'me' else 'no longer treated as yours'}")


REQUESTED = {"start": "Start", "shutdown": "Shutdown", "stop": "Force stop", "reboot": "Reboot",
             "deallocate": "Deallocation", "destroy": "Deletion", "create": "Creation", "clone": "Clone"}


def vm_action(d: Data) -> None:
    _vm_action(d)
    if d.get("released_ip"):
        click.echo(dim(f"  Global IP {d['released_ip']} {'would be' if d['dry_run'] else 'is being'} released."))


def _vm_action(d: Data) -> None:
    name, what = bold(d["name"]), REQUESTED[d["action"]]
    if d["changed"]:
        if d.get("status_after"):
            mark, label, st = _status(d["status_after"])
            ok(f"{what} finished: {name}  {style(f'{mark} {label}', **st)}")
        else:
            ok(f"{what} requested: {name}")
            if d["action"] != "destroy":
                click.echo(dim(f"  Check the status:  mdx vm describe {d['name']}"))
        if d.get("status_after") == "PowerOFF" and d["action"] in ("shutdown", "stop"):
            click.echo(dim(f"  It still holds its CPUs and GPUs. To release them now:  mdx vm deallocate {d['name']}"))
        if d.get("login_user") and not d.get("setup_ssh"):
            click.echo(dim(f"  Log in:  mdx vm login {d['name']}"))
            click.echo(dim(f"  Run your setup script:  mdx vm ssh-configure {d['name']} && mdx vm init {d['name']}"))
    elif d.get("status_after"):
        click.echo(f"{name} is already {_status(d['status_after'])[1].lower()}. Nothing to do.")
    elif d["dry_run"]:
        click.echo(f"{style('Dry run', fg='yellow', bold=True)}  {what} of {name} is allowed. Nothing was changed.")
        if "spec" in d:
            for line in yaml.safe_dump(d["spec"], allow_unicode=True, sort_keys=False).splitlines():
                click.echo(f"  {line}")
    # Otherwise the user said no, and "Aborted" has already been printed.


def vm_init(d: Data) -> None:
    if d["changed"]:
        ok(f"Init script finished on {bold(d['name'])}")
        click.echo(dim(f"  Log in:  mdx vm login {d['name']}"))
    else:
        click.echo(f"Nothing was run. Edit {d['script']}, then:  mdx vm init {d['name']}")


def alias_list(items: list[Data]) -> None:
    if not items:
        click.echo("No aliases. Make one with:  mdx vm alias VM NAME")
    rows([[(v["alias"], {"fg": "magenta", "bold": True}), (v["name"], {})] for v in items])


def alias_set(d: Data) -> None:
    ok(f"{bold(d['name'])} is now also {style(d['alias'], fg='magenta', bold=True)}" if d["alias"] else f"{bold(d['name'])} has no alias now")
    if d["ssh_command"]:
        click.echo(f"  SSH:  {style(d['ssh_command'], fg='cyan', bold=True)}")


def ssh_configure(d: Data) -> None:
    if d["dry_run"]:
        click.echo(f"{style('Dry run', fg='yellow', bold=True)}  Nothing was changed.")
    else:
        ok(f"SSH is set up for {bold(d['name'])}")
    fields([("Global IP", d["host"]), ("User", d["user"]), ("Key", d["identity_file"]),
            ("Open to", "anyone" if d["open_to"] == "0.0.0.0/0" else d["open_to"])])
    click.echo(f"\nLog in with:  {bold(d['command'])}")


def ssh_remove(d: Data) -> None:
    for problem in d["problems"]:
        click.echo(style(f"✘ Could not remove {problem}", fg="red"))
    if d["dry_run"]:
        click.echo(f"{style('Dry run', fg='yellow', bold=True)}  Would remove: {', '.join(d['removed']) or 'nothing on mdx'}")
    elif not d["changed"]:
        click.echo(f"mdx made no SSH settings for {bold(d['name'])}. Nothing to do.")
    elif not d["problems"]:
        ok(f"SSH access to {bold(d['name'])} is being removed (mdx needs a few minutes)")
