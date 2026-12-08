"""`mdx` command line interface (SPEC.md §7)."""

from __future__ import annotations

import dataclasses
import getpass
import json
import os
import sys
import time
import webbrowser
from datetime import datetime
from typing import Any

import click
import yaml

from . import audit, config, pretty, ui, vms
from .client import OFF_STATUSES, VM_STATUSES, MdxClient
from .errors import MdxError, NeedsHuman, NotFoundError, UsageError, WaitTimeout
from .output import emit, emit_error
from .ownership import Registry
from .safety import D, NOT_MINE_FLAG, W, Context, guarded_action

_error_format = "text"
_FORMAT_KEY = "mdxcli.format"
_app: App | None = None  # the running command, for the report at the end

HELP_DESK = "mdx-help@mdx.jp"

VM_COLUMNS = ("id", "name", "status", "owner", "owner_source")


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


def _token_refresh() -> dict[str, Any] | None:
    """What happened to the token during this command. None if the API was not used."""
    client = _app._client if _app else None
    if client is None or client.refresh_status is None:
        return None
    exp = client.token_expires_at()
    return {
        "status": client.refresh_status,
        "error": client.refresh_error,
        "token_expires_at": datetime.fromtimestamp(exp).astimezone().isoformat(timespec="seconds") if exp else None,
        "token_remaining": _remaining(exp),
    }


def _report_token_refresh() -> None:
    """Goes to stderr, so it never mixes with the result on stdout."""
    info = _token_refresh()
    if info is None:
        return
    if _error_format == "json":
        click.echo(json.dumps({"token_refresh": info}, ensure_ascii=False), err=True)
    else:
        pretty.token_refresh(info)


def main() -> None:
    global _app, _error_format
    _app, _error_format = None, "text"
    reported = False
    try:
        cli.main(standalone_mode=False)
    except MdxError as err:
        payload = err.to_dict()
        if _error_format == "json":  # keep stderr a single JSON object
            payload["token_refresh"] = _token_refresh()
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
            _report_token_refresh()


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
    ui.echo("  Try: mdx vm list")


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


@cli.group()
def catalog():
    """VM templates."""


@catalog.command("list")
@pass_app
def catalog_list(app: App):
    """Templates available for deploy."""
    emit(app.client.catalogs(app.project()), app.output, pretty.catalog_list, columns=("uuid", "name", "template_name", "os_name", "os_version", "gpu_required"))


@cli.group("audit")
def audit_group():
    """Local audit log of state-changing commands."""


@audit_group.command("list")
@click.option("--since", help="e.g. 30m, 12h, 7d")
@click.option("--vm", help="VM UUID or name.")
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
@click.argument("vm_ref", metavar="VM")
@pass_app
def vm_describe(app: App, vm_ref):
    """Details of one VM (name or UUID)."""
    v = app.resolve(vm_ref)
    detail = app.client.vm_get(v["id"])
    out = {k: v[k] for k in VM_COLUMNS}
    out["status"] = vms.normalize(detail)["status"] or v["status"]
    for key in ("os_type", "cpu", "memory", "gpu", "pack_type", "pack_num", "service_networks", "storage_networks", "hard_disks"):
        out[key] = detail.get(key) if isinstance(detail, dict) else None
    out["raw"] = detail
    emit(out, app.output, pretty.vm_describe)


@vm.command("history")
@click.argument("vm_ref", metavar="VM")
@click.option("--limit", type=int, default=20, show_default=True)
@pass_app
def vm_history(app: App, vm_ref, limit):
    """Operation history of a VM."""
    v = app.resolve(vm_ref)
    emit(app.client.vm_history(v["id"], limit), app.output, pretty.vm_history, columns=("start_datetime", "end_datetime", "type", "user_name", "status"))


@vm.command("adopt")
@click.argument("vm_ref", metavar="VM")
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
@click.argument("vm_ref", metavar="VM")
@pass_app
def vm_disown(app: App, vm_ref):
    """Stop treating a VM as yours (also overrides the name prefix)."""
    v = app.resolve(vm_ref)
    app.registry().exclude(v["id"], v["name"])
    audit.record(user=app.settings.user, profile=app.settings.profile, project=app.settings.project,
                 command="vm disown", vm_id=v["id"], vm_name=v["name"], owner=v["owner"], result="ok", exit_code=0)
    emit({"id": v["id"], "name": v["name"], "owner": "excluded", "owner_source": None}, app.output, pretty.vm_owner)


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
    "reboot": ("reboot", ("PowerON",), (), []),
}


def _power(app: App, action: str, vm_ref: str, dry_run, yes, not_mine, wait, timeout, **api_kwargs):
    method, targets, noop, warning = POWER[action]
    v = app.resolve(vm_ref)
    if v["status"] in noop:
        emit({"id": v["id"], "name": v["name"], "action": action, "changed": False, "dry_run": dry_run,
              "status_before": v["status"], "status_after": v["status"]}, app.output, pretty.vm_action)
        return
    result = guarded_action(
        app.ctx(), level=W, action=action, vm=v, dry_run=dry_run, yes=yes, not_mine=not_mine, warning=warning,
        run=lambda: getattr(app.client, method)(v["id"], **api_kwargs),
    )
    if result.get("changed") and wait:
        if action == "reboot":
            time.sleep(vms.POLL_INTERVAL)
        result["status_after"] = vms.wait_for(app.client, v["id"], targets, timeout)
    result.pop("response", None)
    emit(result, app.output, pretty.vm_action)


@vm.command("start")
@click.argument("vm_ref", metavar="VM")
@click.option("--service-level", type=click.Choice(["spot", "guarantee"]), default="spot", show_default=True)
@_mutating_options
@pass_app
def vm_start(app: App, vm_ref, service_level, **kw):
    """Power on a VM."""
    _power(app, "start", vm_ref, service_level=service_level, **kw)


@vm.command("shutdown")
@click.argument("vm_ref", metavar="VM")
@_mutating_options
@pass_app
def vm_shutdown(app: App, vm_ref, **kw):
    """Gracefully shut down a VM (recommended)."""
    _power(app, "shutdown", vm_ref, **kw)


@vm.command("stop")
@click.argument("vm_ref", metavar="VM")
@_mutating_options
@pass_app
def vm_stop(app: App, vm_ref, **kw):
    """Force power off a VM."""
    _power(app, "stop", vm_ref, **kw)


@vm.command("reboot")
@click.argument("vm_ref", metavar="VM")
@_mutating_options
@pass_app
def vm_reboot(app: App, vm_ref, **kw):
    """Reboot a VM."""
    _power(app, "reboot", vm_ref, **kw)


# ---------------------------------------------------------------------------
# vm: create / delete
# ---------------------------------------------------------------------------


def _confirm_create(app: App, title: str, spec: dict[str, Any], dry_run: bool, yes: bool, command: str) -> bool:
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
        for line in yaml.safe_dump(spec, allow_unicode=True, sort_keys=False).splitlines():
            box.line(line if "shared_key" not in line else line[:60])
        box.close()
        if not click.confirm("Continue?", default=False, err=True):
            audit.record(**base, result="aborted", exit_code=0)
            ui.echo("Aborted. Nothing was changed.")
            return False
    audit.record(**base, result="ok", exit_code=0)
    return True


def _register_created(app: App, name: str, source: str, wait: bool, timeout: int) -> str | None:
    reg = app.registry()
    reg.add_pending(name, source)
    if not wait:
        return None
    deadline = time.monotonic() + timeout
    while True:
        found = [v for v in vms.list_vms(app.client, app.project(), reg, app.settings.owner_prefix) if v["name"] == name]
        if len(found) == 1:
            reg.add(found[0]["id"], name, source)
            return found[0]["id"]
        if time.monotonic() >= deadline:
            raise WaitTimeout(f"VM '{name}' did not appear within {timeout}s. It stays registered by name.")
        time.sleep(vms.POLL_INTERVAL)


@vm.command("deploy")
@click.option("--spec", "spec_file", type=click.File("r"), required=True, help="YAML spec (see SPEC.md §7.5).")
@click.option("--name", help="Override vm_name in the spec.")
@click.option("--dry-run", is_flag=True)
@click.option("-y", "--yes", is_flag=True)
@click.option("--wait", is_flag=True, help="Wait until the VM appears and record its UUID.")
@click.option("--timeout", type=int, default=1800, show_default=True)
@pass_app
def vm_deploy(app: App, spec_file, name, dry_run, yes, wait, timeout):
    """Create a VM from a template. It is registered as yours."""
    spec = yaml.safe_load(spec_file) or {}
    if name:
        spec["vm_name"] = name
    spec.setdefault("project", app.project())
    if not spec.get("vm_name"):
        raise UsageError("vm_name is required (in the spec or with --name).")
    if not _confirm_create(app, "Deploy VM", spec, dry_run, yes, "vm deploy"):
        emit({"action": "deploy", "name": spec["vm_name"], "changed": False, "dry_run": dry_run, "spec": spec}, app.output, pretty.vm_action)
        return
    resp = app.client.deploy(spec)
    vm_id = _register_created(app, spec["vm_name"], "deploy", wait, timeout)
    emit({"action": "deploy", "name": spec["vm_name"], "id": vm_id, "changed": True, "dry_run": False, "response": resp}, app.output, pretty.vm_action)


@vm.command("clone")
@click.argument("vm_ref", metavar="VM")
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
    vm_id = _register_created(app, name, "clone", wait, timeout)
    emit({"action": "clone", "source": src["id"], "name": name, "id": vm_id, "changed": True, "dry_run": False, "response": resp}, app.output, pretty.vm_action)


@vm.command("destroy")
@click.argument("vm_ref", metavar="VM")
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
    result.pop("response", None)
    emit(result, app.output, pretty.vm_action)


if __name__ == "__main__":
    main()
