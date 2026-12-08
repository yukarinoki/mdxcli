"""`mdx` command line interface (SPEC.md §7)."""

from __future__ import annotations

import copy
import dataclasses
import getpass
import json
import os
import re
import shlex
import subprocess
import sys
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any

import click
import yaml

from . import audit, completion, config, create, initvm, points, pretty, ssh, ui, vms
from .client import OFF_STATUSES, VM_STATUSES, MdxClient
from .errors import ApiError, MdxError, NeedsHuman, NotFoundError, SafetyRefused, UsageError, WaitTimeout
from .output import emit, emit_error
from .ownership import Registry
from .safety import D, NOT_MINE_FLAG, W, Context, guarded_action

_error_format = "text"
_FORMAT_KEY = "mdxcli.format"
_app: App | None = None  # the running command, for the report at the end

HELP_DESK = "mdx-help@mdx.jp"

VM_COLUMNS = ("id", "name", "alias", "status", "owner", "owner_source")


def _set_format(ctx, param, value):
    """Callback of --json / --table. ctx.meta is shared by the whole command chain."""
    global _error_format
    if value:
        if ctx.meta.get(_FORMAT_KEY, param.name) != param.name:
            raise click.UsageError("--json and --table cannot be used together.")
        ctx.meta[_FORMAT_KEY] = _error_format = param.name


def _format_options() -> list[click.Option]:
    return [
        click.Option(["--json", "json"], is_flag=True, expose_value=False, callback=_set_format, help="Output JSON."),
        click.Option(["--table", "table"], is_flag=True, expose_value=False, callback=_set_format, help="Output a table."),
    ]


class FormatCommand(click.Command):
    """Every command accepts --json / --table, so they work at the end of the line."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.params += _format_options()


class FormatGroup(click.Group):
    command_class = FormatCommand
    group_class = type


class App:
    """Per-invocation state, built lazily so that `--help` and `configure` need no token."""

    def __init__(self, profile, project, endpoint, debug):
        self.settings = config.load_settings(profile, project, endpoint)
        self.debug = debug
        self._client: MdxClient | None = None

    @property
    def output(self) -> str:
        return click.get_current_context().meta.get(_FORMAT_KEY, "text")

    @property
    def client(self) -> MdxClient:
        if self._client is None:
            self._client = MdxClient(self.settings, debug=self.debug)
        return self._client

    def project(self) -> str:
        if not self.settings.project:
            raise UsageError("No project set. Use --project or run: mdx configure")
        return self.settings.project

    def registry(self) -> Registry:
        return Registry(self.project())

    def resolve(self, ref: str) -> dict[str, Any]:
        return vms.resolve(self.client, self.settings.project, ref, self.registry(), self.settings.owner_prefix)

    def ctx(self) -> Context:
        return Context(self.client, self.settings.profile, self.settings.project, self.settings.user)


pass_app = click.make_pass_decorator(App)


@click.group(cls=FormatGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--profile", help="Profile name.")
@click.option("--project", help="Project ID (overrides the default project).")
@click.option("--endpoint", help="API base URL.")
@click.option("--no-color", is_flag=True, help="Disable colors.")
@click.option("--debug", is_flag=True, help="Log HTTP requests to stderr (token is never shown).")
@click.pass_context
def cli(ctx, profile, project, endpoint, no_color, debug):
    """mdx I command line interface for shared lab projects.

    Output is for humans. Add --json or --table to any command to change it.
    """
    ui.NO_COLOR = no_color or bool(os.environ.get("NO_COLOR"))
    global _app
    ctx.obj = _app = App(profile, project, endpoint, debug)


cli.params += _format_options()  # also accept them before the command


def _failed_refresh() -> dict[str, Any] | None:
    """Details of an automatic token refresh that failed during this command, else None."""
    client = _app._client if _app else None
    if client is None or client.refresh_status != "failed":
        return None
    exp = client.token_expires_at()
    return {
        "status": client.refresh_status,
        "error": client.refresh_error,
        "token_expires_at": datetime.fromtimestamp(exp).astimezone().isoformat(timespec="seconds") if exp else None,
        "token_remaining": _remaining(exp),
    }


def _report_failed_refresh() -> None:
    """Silent unless the refresh failed. Goes to stderr, so it never mixes with the result on stdout."""
    info = _failed_refresh()
    if info is None:
        return
    if _error_format == "json":
        click.echo(json.dumps({"token_refresh": info}, ensure_ascii=False), err=True)
    else:
        pretty.refresh_failed(info)


def main() -> None:
    global _app, _error_format
    _app, _error_format = None, "text"
    reported = False
    try:
        cli.main(standalone_mode=False)
    except MdxError as err:
        payload = err.to_dict()
        if _error_format == "json":  # keep stderr a single JSON object
            if info := _failed_refresh():
                payload["token_refresh"] = info
            reported = True
        emit_error(payload, _error_format)
        sys.exit(err.exit_code)
    except click.exceptions.Abort:
        ui.echo("Aborted.")
        sys.exit(1)
    except click.ClickException as err:
        err.show()
        sys.exit(2)
    except click.exceptions.Exit as err:
        sys.exit(err.exit_code)
    finally:
        if not reported:
            _report_failed_refresh()


# ---------------------------------------------------------------------------
# configure
# ---------------------------------------------------------------------------


def _ask_token(app: App, current: str | None) -> tuple[str, list[dict[str, Any]]]:
    if current:
        ui.echo(f"Current token: {config.mask_token(current)} (press Enter to keep)")
    for _ in range(3):
        raw = click.prompt("Paste your token here (input is hidden)", hide_input=True, default="", show_default=False, err=True)
        token = config.clean_token(raw) or (current or "")
        if not token:
            ui.echo("A token is required.")
            continue
        settings = dataclasses.replace(app.settings, auto_refresh=False, token_from_env=True)
        try:
            projects = MdxClient(settings, debug=app.debug, token=token).projects()
        except MdxError as err:
            ui.echo(ui._style(f"✘ Token is invalid or expired. Please issue a new one on the portal. ({err.code})", "red"))
            continue
        ui.echo(ui._style("✔ Token is valid.", "green"))
        return token, projects
    raise UsageError("Could not validate a token after 3 attempts.")


def _project_label(p: dict[str, Any]) -> tuple[str, str]:
    pid = str(p.get("uuid") or p.get("id") or p.get("project_id") or "")
    name = str(p.get("name") or p.get("project_name") or pid)
    return pid, name


@cli.group(invoke_without_command=True)
@click.option("--token-only", is_flag=True, help="Only replace the token (after re-issuing it on the portal).")
@click.option("--open", "open_browser", is_flag=True, help="Open the mdx portal in a browser.")
@pass_app
@click.pass_context
def configure(ctx, app: App, token_only, open_browser):
    """Interactive setup (token, project, user name, ...)."""
    if ctx.invoked_subcommand:
        return
    if not ui.is_interactive():
        raise NeedsHuman("mdx configure is interactive. From scripts use: mdx configure set <key> <value>")
    s = app.settings
    portal = s.endpoint + "/"
    if open_browser:
        webbrowser.open(portal)

    ui.echo()
    box = ui.Box()
    box.line("mdxcli setup", bold=True)
    box.line()
    box.line("1. Open the mdx user portal and sign in:")
    box.line("     " + portal)
    box.line('2. Click your user name at the top right, then "Token".')
    box.line('3. Press "Show", copy the token and paste it below.')
    box.line()
    box.line("No token menu on the portal?")
    box.line("  The API may not be enabled for your project. Ask the mdx")
    box.line(f"  help desk ({HELP_DESK}) to enable API access")
    box.line("  for your project.")
    box.close()
    if ui.hyperlink(portal) != portal:
        ui.echo("   " + ui.hyperlink(portal))
    ui.echo()

    current = config.read_credentials(s.profile).get("token")
    token, projects = _ask_token(app, current)
    config.write_token(s.profile, token)
    if token_only:
        ui.echo(ui._style(f"✔ Token saved (profile: {s.profile}).", "green"))
        return

    conf = config.read_config(s.profile)
    ui.echo()
    if projects:
        labels = [_project_label(p) for p in projects]
        if len(labels) == 1:
            conf["project"] = labels[0][0]
            ui.echo(f"Project: {labels[0][1]} ({labels[0][0]}) (the only project you belong to)")
        else:
            ui.echo("Select your default project:")
            default_idx = 1
            for i, (pid, name) in enumerate(labels, 1):
                ui.echo(f"  [{i}] {name} ({pid})")
                if pid == conf.get("project"):
                    default_idx = i
            idx = click.prompt("Project", type=click.IntRange(1, len(labels)), default=default_idx, err=True)
            conf["project"] = labels[idx - 1][0]
    else:
        conf["project"] = click.prompt("Project ID", default=conf.get("project") or "", err=True) or None

    user = click.prompt("Your user name (used for VM ownership)", default=conf.get("user") or getpass.getuser(), err=True)
    conf["user"] = user
    conf["owner_prefix"] = click.prompt("VM name prefix treated as yours", default=conf.get("owner_prefix") or f"{user}-", err=True)
    conf = {k: v for k, v in conf.items() if v is not None and k in config.CONFIG_KEYS}
    config.write_config(s.profile, conf)
    home = config.mdx_home()
    ui.echo()
    ui.echo(ui._style(f"✔ Saved to {home}/config.toml and {home}/credentials.toml (profile: {s.profile})", "green"))

    ui.echo()
    ui.echo("SSH: 'mdx vm login' works as it is. To also use plain 'ssh VM-NAME' and VS Code,")
    ui.echo("one Include line has to be added to your SSH config.")
    path = click.prompt("SSH config file", default=conf.get("ssh_config") or s.ssh_config, err=True)
    config.write_config(s.profile, {**conf, "ssh_config": path})
    _offer_include(path)
    ui.echo("  Try: mdx vm list")
    ui.echo("  Tab completion: mdx completion")


def _offer_include(path: str) -> bool:
    """Ask before touching the user's SSH config. True if it includes our file afterwards."""
    file = Path(path).expanduser()
    if ssh.has_include(file):
        ui.echo(ui._style(f"✔ {path} already includes the mdx settings.", "green"))
        return True
    ui.echo(f"This line will be added at the top of {path} (the rest is not changed):")
    ui.echo(f"  {ssh.include_line()}")
    if not click.confirm("Add it?", default=True, err=True):
        ui.echo("Not added. You can add the line yourself at any time.")
        return False
    backup = ssh.add_include(file)
    ui.echo(ui._style(f"✔ Added.{f' The old file was saved as {backup}' if backup else ''}", "green"))
    return True


@configure.command("set")
@click.argument("key")
@click.argument("value")
@pass_app
def configure_set(app: App, key, value):
    """Set a config value. For the token, pass '-' and give it on stdin."""
    if key == "token":
        if value != "-":
            raise UsageError("Pass the token on stdin so it doesn't end up in shell history: echo $T | mdx configure set token -")
        config.write_token(app.settings.profile, config.clean_token(sys.stdin.read()))
        emit({"key": "token", "saved": True}, app.output, pretty.configure_set)
        return
    if key not in config.CONFIG_KEYS:
        raise UsageError(f"Unknown key '{key}'. Valid keys: token, {', '.join(config.CONFIG_KEYS)}")
    conf = config.read_config(app.settings.profile)
    if key == "refresh_below_min":
        conf[key] = int(value)
    elif key == "auto_refresh":
        conf[key] = value.lower() in ("1", "true", "yes", "on")
    else:
        conf[key] = value
    config.write_config(app.settings.profile, conf)
    emit({"key": key, "value": conf[key]}, app.output, pretty.configure_set)


@configure.command("get")
@click.argument("key")
@pass_app
def configure_get(app: App, key):
    """Show one effective config value."""
    if key == "token":
        value = config.mask_token(config.read_credentials(app.settings.profile).get("token"))
    elif key in config.CONFIG_KEYS:
        value = getattr(app.settings, key)
    else:
        raise UsageError(f"Unknown key '{key}'")
    emit({"key": key, "value": value}, app.output, pretty.configure_get)


@configure.command("list")
@pass_app
def configure_list(app: App):
    """Show the effective configuration (token masked)."""
    data = dataclasses.asdict(app.settings)
    cred = config.read_credentials(app.settings.profile)
    data["token"] = config.mask_token(cred.get("token"))
    data["token_source"] = cred.get("source")
    data["mdx_home"] = str(config.mdx_home())
    emit(data, app.output, pretty.configure_list)


# ---------------------------------------------------------------------------
# auth / project / catalog / audit / api
# ---------------------------------------------------------------------------


@cli.group()
def auth():
    """Token status and refresh."""


def _remaining(exp: float | None) -> str | None:
    if not exp:
        return None
    minutes = int(exp - time.time()) // 60
    return f"{minutes // 60}h {minutes % 60}m" if exp > time.time() else "expired"


def _token_times(app: App) -> dict[str, Any]:
    """When the token was saved and when it expires. ISO 8601 in JSON, shorter for humans."""
    c = app.client
    exp = c.token_expires_at()
    expires = datetime.fromtimestamp(exp).astimezone() if exp else None
    saved = datetime.fromisoformat(c.token_saved_at) if c.token_saved_at else None

    def show(t: datetime | None) -> str | None:
        if t is None:
            return None
        return t.isoformat(timespec="seconds") if app.output == "json" else t.strftime("%Y-%m-%d %H:%M")

    return {"token_saved_at": show(saved), "token_expires_at": show(expires), "token_remaining": _remaining(exp)}


@auth.command("status")
@pass_app
def auth_status(app: App):
    """Check that the token works and when it expires."""
    c = app.client
    try:
        c.projects()
        valid = True
    except MdxError as err:
        if err.exit_code != 3:
            raise
        valid = False
    emit({"valid": valid, "profile": app.settings.profile, "token_source": c.token_source, **_token_times(app)}, app.output, pretty.auth_status)
    if not valid:
        if app.output != "json":
            ui.echo("Issue a new token on the mdx portal and run: mdx configure --token-only")
        sys.exit(3)


@auth.command("refresh")
@pass_app
def auth_refresh(app: App):
    """Exchange the token for a new one (POST /api/refresh/)."""
    app.client.refresh()
    emit({"refreshed": True, "saved": not app.settings.token_from_env, **_token_times(app)}, app.output, pretty.auth_refresh)


@cli.group()
def project():
    """Projects."""


@project.command("list")
@pass_app
def project_list(app: App):
    """Projects you are assigned to."""
    rows = []
    for p in app.client.projects():
        pid, name = _project_label(p)
        rows.append({"id": pid, "name": name, "organization": p.get("organization"),
                     "default": pid == app.settings.project, "raw": p})
    emit(rows, app.output, pretty.project_list, columns=("id", "name", "organization", "default"))


@project.command("users")
@pass_app
def project_users(app: App):
    """Members of the project: ID, email and role."""
    rows = [{"id": u.get("username"), "email": u.get("email"), "admin": bool(u.get("is_project_admin")),
             "locked": bool(u.get("is_locked")), "auth": u.get("auth")} for u in app.client.users(app.project())]
    emit(rows, app.output, pretty.project_users, columns=("id", "email", "admin", "locked", "auth"))


@project.command("points")
@click.option("--all", "show_all", is_flag=True, help="Include used-up and expired points.")
@pass_app
def project_points(app: App, show_all):
    """Points left in the project and how long they last at the current rate."""
    data = app.client.points(app.project())
    now = datetime.now(points.JST)
    items = [points.normalize(p, now) for p in data["results"]]
    usable = [p for p in items if p["usable"]]
    out = {
        "remaining": round(sum(p["remaining"] for p in usable), 2),
        "purchased": round(sum(p["purchased"] for p in usable), 2),
        "updated_at": data["last_consumed"],
        "rate": None,
        "runs_out_at": None,
        "hours_left": None,
        "expires_unused": None,
        "points": items if show_all else usable,
    }
    try:
        running = [v["id"] for v in vms.list_vms(app.client, app.project(), app.registry(), app.settings.owner_prefix) if v["status"] == "PowerON"]
        out["rate"] = points.current_rate(app.client, app.project(), running)
    except (MdxError, KeyError, TypeError, ValueError):
        pass  # the remaining points are still useful without the estimate
    if out["rate"] and usable:
        start = points.parse(data["last_consumed"]) if data["last_consumed"] else now
        end, out["expires_unused"] = points.runs_out(usable, out["rate"]["per_hour"], start)
        out["runs_out_at"] = end.strftime("%Y-%m-%d %H:%M")
        out["hours_left"] = round(max(0.0, (end - now).total_seconds() / 3600), 1)
    emit(out, app.output, lambda d: pretty.project_points(d, show_all), columns=("id", "purchased", "used", "remaining", "expires_at"), rows_key="points")


@cli.group()
def catalog():
    """VM templates."""


@catalog.command("list")
@pass_app
def catalog_list(app: App):
    """Templates available for `mdx vm create`."""
    emit(app.client.catalogs(app.project()), app.output, pretty.catalog_list, columns=("uuid", "name", "template_name", "os_name", "os_version", "gpu_required"))


@cli.group("audit")
def audit_group():
    """Local audit log of state-changing commands."""


@audit_group.command("list")
@click.option("--since", help="e.g. 30m, 12h, 7d")
@click.option("--vm", shell_complete=completion.all_vms, help="VM UUID or name.")
@click.option("--limit", type=int, help="Show only the last N entries.")
@pass_app
def audit_list(app: App, since, vm, limit):
    """Show audit log entries."""
    try:
        rows = audit.read(since, vm, limit)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    emit(rows, app.output, pretty.audit_list, columns=("ts", "command", "vm_name", "owner", "result", "reason"))


@cli.group()
def api():
    """Raw API access (GET only, for debugging)."""


@api.command("get")
@click.argument("path")
@pass_app
def api_get(app: App, path):
    """GET an arbitrary API path, e.g. /api/project/assigned/. Always prints JSON."""
    if not path.startswith("/"):
        path = "/" + path
    emit(app.client.get(path), "json")


# ---------------------------------------------------------------------------
# vm: read
# ---------------------------------------------------------------------------


@cli.group()
def vm():
    """Virtual machines."""


def _task_types(app: App, shown: list[dict[str, Any]]) -> dict[str, str]:
    """Task UUID -> operation name, for VMs with running tasks. One extra request, only when needed."""
    if not any(v["raw"].get("running_tasks") for v in shown):
        return {}
    try:
        return {h["uuid"]: h["type"] for h in app.client.recent_project_history(app.project())}
    except MdxError:
        return {}  # the list is still useful without the names


@vm.command("list")
@click.option("--all", "show_all", is_flag=True, help="Show every VM in the project, not only yours.")
@click.option("--status", type=click.Choice(VM_STATUSES))
@click.option("--name-prefix", help="Only VMs whose name starts with this.")
@pass_app
def vm_list(app: App, show_all, status, name_prefix):
    """Your VMs, plus project-wide totals in `summary`."""
    all_vms = vms.list_vms(app.client, app.project(), app.registry(), app.settings.owner_prefix)
    summary = vms.summarize(all_vms)
    shown = [v for v in all_vms if show_all or v["owner"] == "me"]
    if status:
        shown = [v for v in shown if v["status"] == status]
    if name_prefix:
        shown = [v for v in shown if v["name"].startswith(name_prefix)]
    data = {"summary": summary, "vms": shown}
    emit(data, app.output, lambda d: pretty.vm_list(d, show_all, bool(status or name_prefix), _task_types(app, shown)), columns=VM_COLUMNS, rows_key="vms")
    if app.output == "table":
        click.echo()
        click.echo(f"Project: {summary['project_running']}/{summary['project_total']} running"
                   f" | Yours: {summary['mine_running']}/{summary['mine_total']} running")


@vm.command("describe")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.all_vms)
@pass_app
def vm_describe(app: App, vm_ref):
    """Details of one VM (name or UUID)."""
    v = app.resolve(vm_ref)
    detail = app.client.vm_get(v["id"])
    out = {k: v[k] for k in VM_COLUMNS}
    out["status"] = vms.normalize(detail)["status"] or v["status"]
    for key in ("os_type", "cpu", "memory", "gpu", "pack_type", "pack_num", "service_networks", "storage_networks", "hard_disks"):
        out[key] = detail.get(key) if isinstance(detail, dict) else None
    out.update(_people(app, v["id"]))
    out["raw"] = detail
    emit(out, app.output, pretty.vm_describe)


def _with_emails(app: App, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add user_email to each entry. It is None for System and for people not in the project."""
    emails = app.client.emails(app.project()) if history else {}
    return [{**h, "user_email": emails.get(h.get("user_name"))} for h in history]


def _people(app: App, vm_id: str) -> dict[str, Any]:
    """Who created the VM and who operated it last, as far as the history tells."""
    try:
        history = _with_emails(app, app.client.vm_history(vm_id, limit=100))
    except MdxError:
        history = []
    by_people = [h for h in history if h.get("user_name") not in (None, "", "System")]

    def entry(h: dict[str, Any] | None) -> dict[str, Any] | None:
        return h and {"user": h["user_name"], "email": h["user_email"], "type": h.get("type"), "at": h.get("start_datetime")}

    return {
        "created_by": entry(next((h for h in by_people if h.get("type") == "デプロイ"), None)),
        "last_operation": entry(by_people[0] if by_people else None),
    }


@vm.command("history")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.all_vms)
@click.option("--limit", type=int, default=20, show_default=True)
@pass_app
def vm_history(app: App, vm_ref, limit):
    """Operation history of a VM."""
    v = app.resolve(vm_ref)
    items = _with_emails(app, app.client.vm_history(v["id"], limit))
    emit(items, app.output, pretty.vm_history, columns=("start_datetime", "end_datetime", "type", "user_name", "user_email", "status"))


@vm.command("adopt")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.all_vms)
@pass_app
def vm_adopt(app: App, vm_ref):
    """Register an existing VM as yours (terminal only)."""
    if not ui.is_interactive():
        raise NeedsHuman("mdx vm adopt must be run by a human at a terminal.")
    v = app.resolve(vm_ref)
    if not click.confirm(f"Register '{v['name']}' ({v['id']}) as your VM?", default=False, err=True):
        ui.echo("Aborted.")
        return
    app.registry().add(v["id"], v["name"], "adopt")
    audit.record(user=app.settings.user, profile=app.settings.profile, project=app.settings.project,
                 command="vm adopt", vm_id=v["id"], vm_name=v["name"], owner=v["owner"], result="ok", exit_code=0)
    emit({"id": v["id"], "name": v["name"], "owner": "me", "owner_source": "registry"}, app.output, pretty.vm_owner)


@vm.command("disown")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.my_vms)
@pass_app
def vm_disown(app: App, vm_ref):
    """Stop treating a VM as yours (also overrides the name prefix)."""
    v = app.resolve(vm_ref)
    app.registry().exclude(v["id"], v["name"])
    audit.record(user=app.settings.user, profile=app.settings.profile, project=app.settings.project,
                 command="vm disown", vm_id=v["id"], vm_name=v["name"], owner=v["owner"], result="ok", exit_code=0)
    emit({"id": v["id"], "name": v["name"], "owner": "excluded", "owner_source": None}, app.output, pretty.vm_owner)


@vm.command("alias")
@click.argument("vm_ref", metavar="[VM]", required=False, shell_complete=completion.my_vms)
@click.argument("name", metavar="[NAME]", required=False)
@click.option("--remove", is_flag=True, help="Remove the alias of VM.")
@pass_app
def vm_alias(app: App, vm_ref, name, remove):
    """Give one of your VMs a name of your own. Only you see it.

    Use it wherever a VM name is expected. Without arguments, lists your aliases.
    """
    if not vm_ref:
        mine = [v for v in vms.list_vms(app.client, app.project(), app.registry(), app.settings.owner_prefix) if v["alias"]]
        emit([{k: v[k] for k in ("alias", "name", "id")} for v in mine], app.output, pretty.alias_list, columns=("alias", "name", "id"))
        return
    if bool(name) == remove:
        raise UsageError("Usage: mdx vm alias VM NAME, or mdx vm alias VM --remove")
    v = app.resolve(vm_ref)
    if name:
        if v["owner"] != "me":
            raise SafetyRefused(f"VM '{v['name']}' is not yours (owner: {v['owner']}). Aliases are for your own VMs.", {"owner": v["owner"]})
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) or vms.UUID_RE.match(name):
            raise UsageError("Use letters, digits, '.', '-' and '_' only.")
        for other in vms.list_vms(app.client, app.project(), app.registry(), app.settings.owner_prefix):
            if name == other["name"] or (name == other["alias"] and other["id"] != v["id"]):
                raise UsageError(f"'{name}' is already the name or alias of VM '{other['name']}'.")
        if ssh.existing_host(name, Path(app.settings.ssh_config).expanduser()):
            raise UsageError(f"'{name}' is already a host in {app.settings.ssh_config}. Choose another name.")
    app.registry().set_alias(v["id"], name)
    command = None
    if v["id"] in ssh.load() and ssh.save(v["id"], alias=name).get("host"):
        command = _ssh_command(app, name or v["name"])
    emit({"id": v["id"], "name": v["name"], "alias": name, "ssh_command": command}, app.output, pretty.alias_set)


# ---------------------------------------------------------------------------
# vm: power
# ---------------------------------------------------------------------------


def _mutating_options(f):
    f = click.option("--timeout", type=int, default=600, show_default=True, help="Seconds for --wait.")(f)
    f = click.option("--wait", is_flag=True, help="Wait until the operation completes.")(f)
    f = click.option(NOT_MINE_FLAG, "not_mine", is_flag=True, help="Operate on a VM that is not yours (human at a terminal only).")(f)
    f = click.option("-y", "--yes", is_flag=True, help="Skip the confirmation for your own VM.")(f)
    f = click.option("--dry-run", is_flag=True, help="Check only; don't call the API.")(f)
    return f


POWER = {
    # action: (api method, target statuses, statuses where it's a no-op, extra warning)
    "start": ("power_on", ("PowerON",), ("PowerON",), []),
    "shutdown": ("shutdown", OFF_STATUSES, OFF_STATUSES, []),
    "stop": ("power_off", OFF_STATUSES, OFF_STATUSES, [
        "This will force power off the VM. Unsaved data may be lost.",
        "Use `mdx vm shutdown` for a graceful shutdown.",
    ]),
    "deallocate": ("deallocate", ("Deallocated",), ("Deallocated",), ["Releases the CPUs and GPUs. The disks and their data are kept."]),
    "reboot": ("reboot", ("PowerON",), (), []),
}


def _wait_status(app: App, v: dict[str, Any], targets: tuple[str, ...], timeout: float, label: str, keep: bool = False) -> str:
    with ui.Spinner(label, keep=keep) as sp:
        on_poll = (lambda: sp.note(vms.task_percent(app.client, v["id"]))) if sp.active else None
        return vms.wait_for(app.client, v["id"], targets, timeout, on_poll=on_poll)


def _power(app: App, action: str, vm_ref: str, dry_run, yes, not_mine, wait, timeout, **api_kwargs):
    method, targets, noop, warning = POWER[action]
    v = app.resolve(vm_ref)
    # The private IP usually changes at the next start. Until then a DNAT would only block a global IP,
    # or even open the VM that gets the old address.
    net = ssh.load().get(v["id"], {}) if action == "deallocate" and v["owner"] == "me" else {}
    release = bool(net.get("dnat") or net.get("acls"))
    global_ip = (net.get("dnat") or {}).get("pool_address")
    if v["status"] in noop and release:  # e.g. mdx deallocated it by itself after a shutdown
        _release_deallocated(app, v, global_ip, dry_run, yes)
        return
    if v["status"] in noop:
        emit({"id": v["id"], "name": v["name"], "action": action, "changed": False, "dry_run": dry_run,
              "status_before": v["status"], "status_after": v["status"]}, app.output, pretty.vm_action)
        return
    if action == "deallocate" and v["status"] == "PowerON":
        if vms.tools_running(app.client.vm_get(v["id"])):
            warning = [*warning, "The VM is running. It will be shut down first."]
        else:  # mdx can't shut it down cleanly, so a human has to decide
            warning = [*warning, "VMware Tools is not running in this VM, so mdx will", "FORCE it off. Unsaved data may be lost."]
            yes = False
    if release:
        warning = [*warning, f"Its global IP ({global_ip}) is released, too." if global_ip else "Its SSH access is removed, too.",
                   "`mdx vm login` sets up SSH again when you need it."]
    result = guarded_action(
        app.ctx(), level=W, action=action, vm=v, dry_run=dry_run, yes=yes, not_mine=not_mine, warning=warning,
        run=lambda: getattr(app.client, method)(v["id"], **api_kwargs),
    )
    if action == "deallocate":
        result["released_ip"] = global_ip if release and not result.get("aborted") else None
    if result.get("changed") and release:
        result["released_ip"] = _release_net(app, v)
    if result.get("changed") and wait:
        if action == "reboot":
            time.sleep(vms.POLL_INTERVAL)
        result["status_after"] = _wait_status(app, v, targets, timeout, f"{pretty.REQUESTED[action]} of {v['name']}")
    result.pop("response", None)
    emit(result, app.output, pretty.vm_action)


def _release_net(app: App, v: dict[str, Any]) -> str | None:
    """Remove the DNAT and ACL rules that mdx made for the VM. Doesn't wait for mdx to finish. Returns the released global IP."""
    released = []
    log = _net_record(app, v)

    def record(command, **fields):
        log(command, **fields)
        if command == "dnat delete":
            released.append(fields["dnat"]["pool_address"])

    for problem in ssh.cleanup(app.client, app.project(), v["id"], ui.echo, record, keep_login=True):
        ui.echo(ui._style(f"warning: could not remove {problem}. Try again: mdx vm down {v['name']}", "yellow"))
    return released[0] if released else None


def _release_deallocated(app: App, v: dict[str, Any], global_ip: str | None, dry_run: bool, yes: bool) -> None:
    out = {"id": v["id"], "name": v["name"], "action": "deallocate", "changed": False, "dry_run": dry_run,
           "status_before": v["status"], "status_after": v["status"], "released_ip": global_ip}
    if not dry_run:
        if not yes:
            if not ui.is_interactive():
                raise NeedsHuman("The VM is already deallocated, but its DNAT or ACL is still there. Pass --yes to remove it.", {"global_ip": global_ip})
            ui.echo(f"{v['name']} is already deallocated, but still has {f'the global IP {global_ip}' if global_ip else 'an ACL rule'}.")
            if not click.confirm("Release it?", default=True, err=True):
                ui.echo("Aborted. Nothing was changed.")
                return
        out["released_ip"] = _release_net(app, v)
    emit(out, app.output, pretty.vm_action)


@vm.command("start")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.my_vms)
@click.option("--service-level", type=click.Choice(["spot", "guarantee"]), default="spot", show_default=True)
@_mutating_options
@pass_app
def vm_start(app: App, vm_ref, service_level, **kw):
    """Power on a VM."""
    _power(app, "start", vm_ref, service_level=service_level, **kw)


@vm.command("shutdown")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.my_vms)
@_mutating_options
@pass_app
def vm_shutdown(app: App, vm_ref, **kw):
    """Gracefully shut down a VM (recommended)."""
    _power(app, "shutdown", vm_ref, **kw)


@vm.command("stop")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.my_vms)
@_mutating_options
@pass_app
def vm_stop(app: App, vm_ref, **kw):
    """Force power off a VM."""
    _power(app, "stop", vm_ref, **kw)


@vm.command("deallocate")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.my_vms)
@_mutating_options
@pass_app
def vm_deallocate(app: App, vm_ref, **kw):
    """Release the CPUs and GPUs of a VM, keeping its disks. Shuts it down if it is running.

    Also releases the global IP (DNAT) and the ACL rules that mdx made for it.
    """
    _power(app, "deallocate", vm_ref, **kw)


def _add_alias(name: str, command: click.Command, help: str) -> None:
    other = copy.copy(command)
    other.help = help
    vm.add_command(other, name)


_add_alias("up", vm_start, "Same as `start`.")
_add_alias("down", vm_deallocate, "Same as `deallocate`: shut down and release the CPUs, GPUs and the global IP. The disks are kept.")


@vm.command("reboot")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.my_vms)
@_mutating_options
@pass_app
def vm_reboot(app: App, vm_ref, **kw):
    """Reboot a VM."""
    _power(app, "reboot", vm_ref, **kw)


@cli.command("completion")
@click.argument("shell", type=click.Choice(completion.SHELLS), required=False)
@click.option("--print", "print_only", is_flag=True, help="Print the completion script instead of installing it.")
def completion_cmd(shell, print_only):
    """Set up Tab completion for your shell (bash, zsh or fish). Asks before changing anything."""
    shell = shell or completion.detect_shell()
    script = completion.script(cli, shell)
    if print_only:
        click.echo(script)
        return
    if not ui.is_interactive():
        raise NeedsHuman("mdx completion must be run by a human at a terminal. To only see the script, add --print.")
    path, rc = completion.script_path(shell), completion.rc_path(shell)
    if not completion.has_line(shell):
        ui.echo(f"This line will be added at the end of {rc} (the rest is not changed):")
        ui.echo(f"  {completion.rc_line(shell)}")
    else:
        ui.echo(f"This file will be written: {path}")
    if not click.confirm("Continue?", default=True, err=True):
        ui.echo("Nothing was changed.")
        return
    config.atomic_write(path, (script + "\n").encode())
    if not completion.has_line(shell):
        completion.add_line(shell)
    ui.echo(ui._style("✔ Tab completion is set up. Open a new terminal to use it.", "green"))


# ---------------------------------------------------------------------------
# vm: create / delete
# ---------------------------------------------------------------------------


def _confirm_create(app: App, title: str, spec: dict[str, Any], dry_run: bool, yes: bool, command: str,
                    summary: list[tuple[str, str]] | None = None) -> bool:
    name = spec.get("vm_name", "")
    prefix = app.settings.owner_prefix
    if prefix and not str(name).startswith(prefix):
        ui.echo(ui._style(f"warning: VM name '{name}' doesn't start with '{prefix}'. Others won't be able to tell it is yours.", "yellow"))
    base = dict(user=app.settings.user, profile=app.settings.profile, project=app.settings.project,
                command=command, vm_id=None, vm_name=name, owner="me", dry_run=dry_run)
    if dry_run:
        audit.record(**base, result="dry_run", exit_code=0)
        return False
    if not yes:
        if not ui.is_interactive():
            audit.record(**base, result="refused", exit_code=11)
            raise NeedsHuman("Confirmation is required. Pass --yes after the user has approved the spec.")
        box = ui.Box(title, color="yellow")
        if summary:
            for label, value in summary:
                box.line(f"{label:<8} {value}")
        else:
            for line in yaml.safe_dump(spec, allow_unicode=True, sort_keys=False).splitlines():
                box.line(line if "shared_key" not in line else line[:60])
        box.close()
        if not click.confirm("Continue?", default=False, err=True):
            audit.record(**base, result="aborted", exit_code=0)
            ui.echo("Aborted. Nothing was changed.")
            return False
    audit.record(**base, result="ok", exit_code=0)
    return True


def _register_created(app: App, name: str, source: str, wait: bool, timeout: int) -> tuple[str | None, str | None]:
    """Record the new VM as ours. With wait, return (id, status) once creation has finished."""
    reg = app.registry()
    reg.add_pending(name, source)
    if not wait:
        return None, None
    with ui.Spinner(f"Creating {name} (usually 1 to 2 minutes; Ctrl-C stops waiting, not the creation)") as sp:
        return _wait_created(app, reg, name, source, timeout, sp)


def _wait_created(app: App, reg: Registry, name: str, source: str, timeout: int, sp: ui.Spinner) -> tuple[str, str]:
    deadline = time.monotonic() + timeout
    vm_id = None
    while True:
        found = [v for v in vms.list_vms(app.client, app.project(), reg, app.settings.owner_prefix)
                 if (v["id"] == vm_id if vm_id else v["name"] == name)]
        if len(found) == 1:
            if vm_id is None:
                vm_id = found[0]["id"]
                reg.add(vm_id, name, source)
            if found[0]["status"] != "Deploying" and not found[0]["raw"].get("running_tasks"):
                return vm_id, found[0]["status"]
            sp.note(vms.percent(found[0]["raw"].get("running_tasks") or []))
        elif vm_id:
            raise ApiError(f"VM '{name}' disappeared while it was being created. Check the history on the mdx portal.")
        if time.monotonic() >= deadline:
            raise WaitTimeout(f"VM '{name}' was not ready within {timeout}s. Creation may still be running: mdx vm list")
        time.sleep(vms.POLL_INTERVAL)


@vm.command("create")
@click.option("--spec", "spec_file", type=click.File("r"), help="Read the settings from a YAML file instead of asking (SPEC.md §7.5).")
@click.option("--name", help="VM name. Overrides vm_name in the spec.")
@click.option("--dry-run", is_flag=True, help="Show the settings without creating the VM.")
@click.option("-y", "--yes", is_flag=True, help="Skip the final confirmation.")
@click.option("--wait/--no-wait", default=None, help="Wait until creation finishes. Default: wait, unless --spec is given.")
@click.option("--timeout", type=int, default=1800, show_default=True)
@pass_app
def vm_create(app: App, spec_file, name, dry_run, yes, wait, timeout):
    """Create a VM. Asks for the settings step by step. It is registered as yours."""
    summary = login = init = None
    setup_ssh = False
    if spec_file:
        spec = yaml.safe_load(spec_file) or {}
        if name:
            spec["vm_name"] = name
        spec.setdefault("project", app.project())
        if not spec.get("vm_name"):
            raise UsageError("vm_name is required (in the spec or with --name).")
    elif ui.is_interactive():
        taken = {n for v in vms.list_vms(app.client, app.project(), app.registry(), app.settings.owner_prefix) for n in (v["name"], v["alias"]) if n}
        spec, summary, login = create.ask(app.client, app.project(), app.settings.owner_prefix, taken, name)
        wait = True if wait is None else wait
        if wait and spec["power_on"] and spec["os_type"] == "Linux" and not dry_run:
            setup_ssh, init = _ask_after_create()
            if setup_ssh:
                summary = [*summary, ("Then", "set up SSH (DNAT, ACL)" + (f" and run {init[0].name}" if init else ""))]
        ui.echo()
    else:
        raise UsageError("Not at a terminal, so the settings can't be asked. Pass them with --spec FILE.")
    if not _confirm_create(app, "Create VM", spec, dry_run, yes, "vm create", summary):
        emit({"action": "create", "name": spec["vm_name"], "changed": False, "dry_run": dry_run, "spec": spec}, app.output, pretty.vm_action)
        return
    resp = app.client.deploy(spec)
    vm_id, status_after = _register_created(app, spec["vm_name"], "create", bool(wait), timeout)
    if vm_id and login:
        ssh.save(vm_id, name=spec["vm_name"], user=login, identity_file=_private_key_of(spec["shared_key"]))
    emit({"action": "create", "name": spec["vm_name"], "id": vm_id, "status_after": status_after, "changed": True, "dry_run": False,
          "login_user": login, "setup_ssh": setup_ssh, "init_script": str(init[0]) if init else None, "response": resp}, app.output, pretty.vm_action)
    if setup_ssh and vm_id:
        _after_create(app, vm_id, spec["vm_name"], init)


def _ask_after_create() -> tuple[bool, tuple[Path, bytes] | None]:
    """Asked before the VM is created, so that everything afterwards runs unattended."""
    ui.echo()
    ui.echo("Set up SSH when it is ready? (uses a global IP of the project and opens port 22 to you)")
    if not click.confirm("  >", default=True, err=True):
        return False, None
    path = initvm.default_path()
    if not path.exists():
        return True, None
    ui.echo()
    ui.echo(f"Then run your init script? ({path})")
    # Read it now: a problem should show up before the VM exists.
    return True, (path, initvm.read(path)) if click.confirm("  >", default=True, err=True) else None


def _after_create(app: App, vm_id: str, name: str, init: tuple[Path, bytes] | None) -> None:
    try:
        v = app.resolve(vm_id)
        if v["status"] != "PowerON":  # mdx is about to start it by itself
            _wait_status(app, v, ("PowerON",), 600, f"Starting {name}", keep=True)
            v = app.resolve(vm_id)
        _, command = _reach(app, v)
    except MdxError:
        ui.echo(ui._style(f"The VM was created, but SSH is not ready. To continue:  mdx vm ssh-configure {name}", "yellow"))
        raise
    if init:
        _run_init(app, v, command, *init)
        ui.echo(f"{ui._style('✔', 'green', True)} Init script finished on {name}")
    else:
        ui.echo(f"{ui._style('✔', 'green', True)} SSH is ready")
        ui.echo(f"  Run your setup script:  mdx vm init {name}")
    ui.echo(f"  Log in:  {ui._style(_ssh_command(app, name), 'cyan', True)}")


# The old name, kept so that existing scripts work.
_deploy = copy.copy(vm_create)
_deploy.hidden = True
vm.add_command(_deploy, "deploy")


@vm.command("clone")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.all_vms)
@click.option("--name", required=True, help="Name of the new VM.")
@click.option("--spec", "spec_file", type=click.File("r"), help="Extra clone parameters (YAML).")
@click.option("--service-level", type=click.Choice(["spot", "guarantee"]))
@click.option("--pack-type", type=click.Choice(["gpu", "cpu"]))
@click.option("--pack-num", type=int)
@click.option("--dry-run", is_flag=True)
@click.option("-y", "--yes", is_flag=True)
@click.option("--wait", is_flag=True)
@click.option("--timeout", type=int, default=1800, show_default=True)
@pass_app
def vm_clone(app: App, vm_ref, name, spec_file, service_level, pack_type, pack_num, dry_run, yes, wait, timeout):
    """Clone a VM (the source may be anyone's). The new VM is registered as yours."""
    src = app.resolve(vm_ref)
    spec = (yaml.safe_load(spec_file) or {}) if spec_file else {}
    spec.update({"project": spec.get("project") or app.project(), "vm_name": name})
    for key, val in (("service_level", service_level), ("pack_type", pack_type), ("pack_num", pack_num)):
        if val is not None:
            spec[key] = val
    if not _confirm_create(app, f"Clone VM from {src['name']}", spec, dry_run, yes, "vm clone"):
        emit({"action": "clone", "source": src["id"], "name": name, "changed": False, "dry_run": dry_run, "spec": spec}, app.output, pretty.vm_action)
        return
    resp = app.client.clone(src["id"], spec)
    vm_id, status_after = _register_created(app, name, "clone", wait, timeout)
    emit({"action": "clone", "source": src["id"], "name": name, "id": vm_id, "status_after": status_after, "changed": True, "dry_run": False, "response": resp}, app.output, pretty.vm_action)


# ---------------------------------------------------------------------------
# vm: ssh
# ---------------------------------------------------------------------------


def _private_key_of(public_key: str | None = None) -> str | None:
    """The private key file next to a public key in ~/.ssh. Without an argument, the first one."""
    for pub in sorted((Path.home() / ".ssh").glob("*.pub")):
        try:
            if pub.with_suffix("").is_file() and public_key in (None, create.read_public_key(str(pub))):
                return f"~/.ssh/{pub.stem}"
        except UsageError:
            pass
    return None


def _net_record(app: App, v: dict[str, Any]):
    return lambda command, **fields: audit.record(
        user=app.settings.user, profile=app.settings.profile, project=app.settings.project, command=command,
        vm_id=v["id"], vm_name=v["name"], owner=v["owner"], result="ok", exit_code=0, **fields)


def _ssh_prepare(app: App, v: dict[str, Any], user: str | None, key: str | None, source: str | None,
                 dry_run: bool = False, confirm: bool = True, yes: bool = False) -> dict[str, Any]:
    """Make the VM reachable by SSH and save its settings. Always shows the changes; asks first if confirm is set.

    yes: the user has already agreed, so don't ask, and don't require a terminal.
    """
    if v["owner"] != "me":
        raise SafetyRefused(f"VM '{v['name']}' is not yours (owner: {v['owner']}). mdx only sets up SSH for your own VMs.", {"owner": v["owner"]})
    entry = ssh.load().get(v["id"], {})
    human = ui.is_interactive() and not dry_run
    user = user or entry.get("user")
    if not user:
        user = click.prompt("Login user of the VM", default="mdx-user01", err=True) if human else "mdx-user01"
    user = ssh.check_user(user)
    key = key or entry.get("identity_file")
    if not key:
        key = _private_key_of()
        if human:
            key = click.prompt("Private key file", default=key, err=True)
    key = ssh.check_key(key) if key else None

    if v["status"] != "PowerON":
        if dry_run:
            raise UsageError(f"VM '{v['name']}' is not running. Its IP address is only known while it runs.")
        ui.echo(ui._style(f"VM '{v['name']}' is not running ({v['status']}).", "yellow"))
        started = guarded_action(app.ctx(), level=W, action="start", vm=v, yes=yes or not confirm, run=lambda: app.client.power_on(v["id"]))
        if not started.get("changed"):
            raise click.exceptions.Exit(1)
        _wait_status(app, v, ("PowerON",), 600, f"Starting {v['name']}", keep=True)
    found = ssh.private_ip(app.client.vm_get(v["id"]))
    if not found:
        with ui.Spinner("Waiting for a private IP (about 2 min)", keep=True) as sp:
            found = ssh.wait_private_ip(app.client, v["id"], sp, None if confirm or source else entry.get("host"))
        if not found:  # what was set up last time still works
            ssh.save(v["id"], user=user, identity_file=key)
            return {}
    p = ssh.plan(app.client, app.project(), entry, *found, source)

    if p["changes"]:
        lines = []
        if p["dnat"]:
            lines.append(f"Global IP: {p['host']} -> {found[0]} ({'new' if p['dnat']['action'] == 'create' else 'updated'} DNAT)")
        if p["acl"]:
            lines.append(f"Allow SSH (port 22) from {p['source']} (new ACL rule)")
        lines += [f"Remove your old rule for {r['src_address']}/{r['src_mask']}" for r in p["acl_remove"]]
        if not dry_run and not yes and not ui.is_interactive():
            raise NeedsHuman("This would change the DNAT or ACL of the project. Pass --yes after the user has approved the changes.", {"changes": lines})
        box = ui.Box("Open SSH to the internet", color="yellow")
        box.line(f"VM: {v['name']}")
        box.line()
        for line in lines:
            box.line(line)
        if p["open_to_anyone"]:
            box.line()
            box.line("An existing ACL rule lets ANYONE reach port 22 of this VM.", color="red")
            box.line("Other ports may be open too. Use keys, not passwords.")
        box.close()
        if not dry_run:
            if confirm and not yes and not click.confirm("Continue?", default=False, err=True):
                ui.echo("Aborted. Nothing was changed.")
                raise click.exceptions.Exit(1)
            ssh.save(v["id"], name=v["name"], user=user, identity_file=key)
            ssh.apply(app.client, app.project(), v["id"], p, _net_record(app, v))
    elif p["open_to_anyone"]:
        ui.echo(ui._style("Note: an existing ACL rule lets anyone reach port 22 of this VM.", "yellow"))
    if not dry_run:
        ssh.save(v["id"], name=v["name"], alias=v["alias"], user=user, identity_file=key, host=p["host"])
    return {"id": v["id"], "name": v["name"], "host": p["host"], "user": user, "identity_file": key, "open_to": p["source"],
            "changed": p["changes"] and not dry_run, "dry_run": dry_run}


def _ssh_options(f):
    for option in (
        click.option("--from", "source", metavar="ADDRESS", help="Who may connect, e.g. 203.0.113.5 or 203.0.113.0/24. Default: this machine's public IP."),
        click.option("--key", type=click.Path(), metavar="FILE", help="Private key for login."),
        click.option("--user", help="Login user of the VM."),
    ):
        f = option(f)
    return f


@vm.command("login")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.my_vms)
@_ssh_options
@pass_app
def vm_login(app: App, vm_ref, user, key, source):
    """Log in to a VM by SSH. Starts it and sets up DNAT and ACL if needed, without asking."""
    if not ui.is_interactive():
        raise NeedsHuman("mdx vm login must be run by a human at a terminal.")
    v = app.resolve(vm_ref)
    entry, command = _reach(app, v, user, key, source)
    if entry:
        _connect(app, v, entry)
    raise click.exceptions.Exit(subprocess.call(command))


def _reach(app: App, v: dict[str, Any], user: str | None = None, key: str | None = None,
           source: str | None = None, setup: bool = True) -> tuple[dict[str, Any] | None, list[str]]:
    """Make the VM answer on SSH. Returns our settings (None if the user's own SSH config is used) and the ssh command.

    Without setup, nothing is started or changed: a VM that doesn't answer is an error.
    """
    entry = ssh.load().get(v["id"], {})
    if entry.get("host") and not (user or key or source):
        if ssh.reachable(entry["host"]):
            return entry, ssh.command(v["id"], entry)
        if setup:
            ui.echo(ui._style(f"{entry['host']} doesn't answer. Checking the VM.", "yellow"))
    elif not entry.get("host"):
        path = Path(app.settings.ssh_config).expanduser()
        own = ssh.existing_host(v["name"], path)
        # Through a proxy we can't test the address ourselves, so let ssh try.
        if own and (own.get("proxyjump") or own.get("proxycommand") or ssh.reachable(own["hostname"], int(own.get("port", 22)))):
            ui.echo(f"Using '{ssh.alias(v['name'])}' in {app.settings.ssh_config}.")
            return None, ["ssh", "-F", str(path), ssh.alias(v["name"])]
    if not setup:
        raise MdxError(f"Can't reach '{v['name']}' by SSH (VM status: {v['status']}). Nothing was changed. "
                       f"Set up SSH first, then try again:  mdx vm ssh-configure {v['name']}", {"status": v["status"]})
    _ssh_prepare(app, v, user, key, source, confirm=False)
    entry = ssh.load()[v["id"]]
    deadline = time.monotonic() + 120  # sshd may still be starting
    with ui.Spinner(f"Waiting for {entry['host']} to answer"):
        while not ssh.reachable(entry["host"]):
            if time.monotonic() >= deadline:
                raise ApiError(f"DNAT and ACL are set, but {entry['host']} port 22 doesn't answer. Is sshd running? The console on the mdx portal may help.")
            time.sleep(ssh.POLL_INTERVAL)
    return entry, ssh.command(v["id"], entry)


def _run_init(app: App, v: dict[str, Any], command: list[str], path: Path, script: bytes) -> None:
    ui.echo(ui._style(f"→ Running {path} on {v['name']}", "green", True))
    ui.echo("  Ctrl-C stops watching, not the script.")
    ui.echo()
    base = dict(user=app.settings.user, profile=app.settings.profile, project=app.settings.project, command="vm init",
                vm_id=v["id"], vm_name=v["name"], owner=v["owner"], script=str(path))
    try:
        initvm.run(command, script, v["name"])
    except KeyboardInterrupt:
        audit.record(**base, result="detached", exit_code=130)
        ui.echo(f"\nStopped watching. If the script had started, it keeps running. Its log on the VM:  {initvm.REMOTE_LOG}")
        raise click.exceptions.Exit(130)
    except MdxError as e:
        audit.record(**base, result="error", exit_code=e.exit_code)
        raise
    audit.record(**base, result="ok", exit_code=0)


@vm.command("init")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.my_vms)
@click.option("--script", "script_file", type=click.Path(), metavar="FILE", help="Script to run. Default: ~/.mdxcli/init.sh")
@pass_app
def vm_init(app: App, vm_ref, script_file):
    """Run your setup script on one of your VMs. SSH must already work (see ssh-configure)."""
    if not ui.is_interactive():
        raise NeedsHuman("mdx vm init must be run by a human at a terminal.")
    v = app.resolve(vm_ref)
    if v["owner"] != "me":
        raise SafetyRefused(f"VM '{v['name']}' is not yours (owner: {v['owner']}). mdx only runs scripts on your own VMs.", {"owner": v["owner"]})
    _, command = _reach(app, v, setup=False)
    path = Path(script_file).expanduser() if script_file else initvm.default_path()
    out = {"action": "init", "id": v["id"], "name": v["name"], "script": str(path), "changed": False}
    if not script_file and not path.exists():
        initvm.write_template()
        ui.echo(initvm.TEMPLATE)
        ui.echo(ui._style(f"You had no init script, so this one was written to {path}.", "yellow"))
        if not click.confirm("Run it as it is? (N: edit it first)", default=False, err=True):
            emit(out, app.output, pretty.vm_init)
            return
    _run_init(app, v, command, path, initvm.read(path))
    emit({**out, "changed": True}, app.output, pretty.vm_init)


def _ssh_command(app: App, name: str) -> str:
    """The shortest plain ssh command that works with the SSH config as it is now."""
    path = Path(app.settings.ssh_config).expanduser()
    if not ssh.has_include(path):
        path = ssh.ssh_config_path()
    elif path == Path.home() / ".ssh" / "config":
        return f"ssh {ssh.alias(name)}"
    home = f"{Path.home()}/"
    shown = f"~/{str(path).removeprefix(home)}" if str(path).startswith(home) and " " not in str(path) else shlex.quote(str(path))
    return f"ssh -F {shown} {ssh.alias(name)}"


def _connect(app: App, v: dict[str, Any], entry: dict[str, Any]) -> None:
    ui.echo(ui._style(f"→ {entry['user']}@{v['name']} ({entry['host']})", "green", True))
    ui.echo(f"  Same as:  {ui._style(_ssh_command(app, v['alias'] or v['name']), 'cyan', True)}")
    ui.echo()
    raise click.exceptions.Exit(subprocess.call(ssh.command(v["id"], entry)))


@vm.command("ssh-configure")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.my_vms)
@_ssh_options
@click.option("--remove", is_flag=True, help="Undo: remove the DNAT, ACL rules and SSH settings that mdx made for this VM.")
@click.option("--dry-run", is_flag=True, help="Show what would change.")
@click.option("-y", "--yes", is_flag=True, help="Skip the confirmation. Your SSH config is still never changed without asking.")
@pass_app
def vm_ssh_configure(app: App, vm_ref, user, key, source, remove, dry_run, yes):
    """Set up SSH to a VM (DNAT, ACL, SSH config) and show the login command."""
    if remove:
        _ssh_remove(app, _resolve_or_deleted(app, vm_ref), dry_run, yes)
        return
    v = app.resolve(vm_ref)
    path = Path(app.settings.ssh_config).expanduser()
    if not dry_run and not ssh.load().get(v["id"], {}).get("host"):
        own = ssh.existing_host(v["name"], path)
        if own and not ui.is_interactive():
            raise NeedsHuman(f"{app.settings.ssh_config} already has '{ssh.alias(v['name'])}'. A human has to decide at a terminal which settings to use.")
        if own and not click.confirm(f"{app.settings.ssh_config} already has '{ssh.alias(v['name'])}' ({own['hostname']}). Let the mdx settings take precedence?", default=False, err=True):
            ui.echo("Aborted. Nothing was changed.")
            return
    out = _ssh_prepare(app, v, user, key, source, dry_run, yes=yes)
    if not ssh.has_include(path) and not dry_run and ui.is_interactive():
        ui.echo()
        _offer_include(app.settings.ssh_config)
    out["command"] = _ssh_command(app, v["alias"] or v["name"])
    emit(out, app.output, pretty.ssh_configure)


def _resolve_or_deleted(app: App, ref: str) -> dict[str, Any]:
    """Also finds deleted VMs whose DNAT or ACL could not be removed at the time."""
    try:
        return app.resolve(ref)
    except NotFoundError:
        for vm_id, e in ssh.load().items():
            if ref in (vm_id, e.get("name")):
                return {"id": vm_id, "name": e["name"], "status": None, "owner": "me"}
        raise


def _ssh_remove(app: App, v: dict[str, Any], dry_run: bool, yes: bool) -> None:
    entry = ssh.load().get(v["id"], {})
    lines = ([f"DNAT {entry['dnat']['pool_address']} -> {entry['dnat']['dst_address']}"] if entry.get("dnat") else []) + [
        f"ACL rule: {a['src_address']}/{a['src_mask']} -> {a['dst_address']} port {a['dst_port']}" for a in entry.get("acls") or []]
    out = {"id": v["id"], "name": v["name"], "removed": lines, "changed": False, "dry_run": dry_run, "problems": []}
    if entry and not dry_run:
        if not yes and not ui.is_interactive():
            raise NeedsHuman("Confirmation is required. Pass --yes after the user has approved the changes.", {"changes": lines})
        box = ui.Box("Remove SSH access", color="yellow")
        for line in [f"VM: {v['name']}", *lines, "SSH settings written by mdx"]:
            box.line(line)
        box.close()
        if not yes and not click.confirm("Continue?", default=False, err=True):
            ui.echo("Aborted. Nothing was changed.")
            return
        out["problems"] = ssh.cleanup(app.client, app.project(), v["id"], ui.echo, _net_record(app, v))
        out["changed"] = True
    emit(out, app.output, pretty.ssh_remove)


@vm.command("destroy")
@click.argument("vm_ref", metavar="VM", shell_complete=completion.my_vms)
@click.option("--dry-run", is_flag=True)
@click.option(NOT_MINE_FLAG, "not_mine", is_flag=True, help="Delete a VM that is not yours (human at a terminal only).")
@pass_app
def vm_destroy(app: App, vm_ref, dry_run, not_mine):
    """Delete a VM and all of its disks. Requires typing the VM name."""
    v = app.resolve(vm_ref)
    result = guarded_action(app.ctx(), level=D, action="destroy", vm=v, dry_run=dry_run, yes=False,
                            not_mine=not_mine, run=lambda: app.client.destroy(v["id"]))
    if result.get("changed"):
        app.registry().forget(v["id"])
        for problem in ssh.cleanup(app.client, app.project(), v["id"], ui.echo, _net_record(app, v)):
            ui.echo(ui._style(f"warning: could not remove {problem}. Try later: mdx vm ssh-configure {v['name']} --remove", "yellow"))
    result.pop("response", None)
    emit(result, app.output, pretty.vm_action)


if __name__ == "__main__":
    main()
