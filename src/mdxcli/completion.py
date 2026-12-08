"""Tab completion (SPEC.md §7.12): VM names, and setting it up in the user's shell."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any

import click
from click.shell_completion import CompletionItem, get_completion_class

from . import config, vms
from .client import MdxClient
from .errors import UsageError
from .ownership import Registry

SHELLS = ("bash", "zsh", "fish")
MAX_AGE = 300  # seconds before Tab asks the API again
TIMEOUT = 2.0  # never keep someone waiting at the prompt for longer (per request)
# The shell puts candidates on the command line unquoted, and anyone in the project can name a VM `$(...)`.
SAFE_NAME = re.compile(r"\w[\w.-]*")
NOTE = "# Tab completion of mdx. Delete these two lines to undo."


# ---- VM names ------------------------------------------------------------------------


def _known(settings: config.Settings, registry: Registry) -> list[dict[str, Any]]:
    cached = vms.read_names(settings.project)
    if cached and 0 <= time.time() - cached["at"] < MAX_AGE:
        return cached["vms"]
    try:
        # Completion must not change anything, so don't refresh the token either.
        client = MdxClient(dataclasses.replace(settings, auto_refresh=False))
        client.http.timeout = TIMEOUT
        vms.list_vms(client, settings.project, registry, settings.owner_prefix)
        cached = vms.read_names(settings.project)
    except Exception:
        pass  # old names are better than none
    return cached["vms"] if cached else []


def _complete(ctx: click.Context, incomplete: str, mine_only: bool) -> list[CompletionItem]:
    # Whatever goes wrong, the user is in the middle of typing: say nothing.
    with contextlib.suppress(Exception), contextlib.redirect_stderr(io.StringIO()):
        opts = ctx.find_root().params
        settings = config.load_settings(opts.get("profile"), opts.get("project"), opts.get("endpoint"))
        registry = Registry(settings.project)
        items: dict[str, CompletionItem] = {}
        for v in _known(settings, registry):
            if mine_only and not registry.classify(v["id"], v["name"], settings.owner_prefix).is_mine:
                continue
            alias = registry.alias_of(v["id"])
            for name, help in ((alias, v["name"]), (v["name"], None)):
                if name and name.startswith(incomplete) and SAFE_NAME.fullmatch(name):
                    items.setdefault(name, CompletionItem(name, help=help))
        return [items[n] for n in sorted(items)]
    return []


def my_vms(ctx, param, incomplete):
    return _complete(ctx, incomplete, mine_only=True)


def all_vms(ctx, param, incomplete):
    return _complete(ctx, incomplete, mine_only=False)


# ---- setup ---------------------------------------------------------------------------


def detect_shell() -> str:
    shell = Path(os.environ.get("SHELL", "")).name
    if shell not in SHELLS:
        raise UsageError(f"Can't tell which shell you use. Run: mdx completion {'|'.join(SHELLS)}")
    return shell


def script(cli: click.Command, shell: str) -> str:
    text = get_completion_class(shell)(cli, {}, "mdx", "_MDX_COMPLETE").source()
    if shell == "zsh":  # compdef only exists after compinit
        text = "(( $+functions[compdef] )) || { autoload -Uz compinit && compinit }\n" + text
    return text


def script_path(shell: str) -> Path:
    if shell == "fish":  # fish loads this by itself
        return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "fish" / "completions" / "mdx.fish"
    return config.mdx_home() / f"completion.{shell}"


def rc_path(shell: str) -> Path | None:
    if shell == "fish":
        return None
    return (Path(os.environ.get("ZDOTDIR") or Path.home()) if shell == "zsh" else Path.home()) / f".{shell}rc"


def rc_line(shell: str) -> str:
    path = shlex.quote(str(script_path(shell)))
    return f"[ -f {path} ] && . {path}"


def has_line(shell: str) -> bool:
    rc = rc_path(shell)
    return rc is None or (rc.exists() and rc_line(shell) in rc.read_text(errors="replace").splitlines())


def add_line(shell: str) -> None:
    rc = rc_path(shell)
    old = rc.read_bytes() if rc.exists() else b""
    with open(rc, "ab") as f:  # append only: the rest of the file is the user's
        f.write((("\n" if old and not old.endswith(b"\n") else "") + f"\n{NOTE}\n{rc_line(shell)}\n").encode())
