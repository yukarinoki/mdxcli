"""The questions of `mdx vm create` (SPEC.md §7.5). Everything is shown on stderr."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Callable, Sequence

import click

from . import ui
from .client import MdxClient
from .errors import MdxError, UsageError
from .points import PACK_PER_HOUR

# What one pack contains: https://mdx.jp/mdx1/p/guide/charge
CPU_PACK_GB = 1.51
GPU_PACK = "1 GPU + 18 CPU cores + 57.6 GB memory"
MAX_PACKS = {"cpu": 152, "gpu": 8}  # one node

KEY_TYPES = ("ssh-rsa", "ssh-ed25519", "ecdsa-sha2-", "sk-ssh-", "sk-ecdsa-")


def _title(text: str) -> None:
    ui.echo()
    ui.echo(ui._style(text, "cyan", True))


def _choose(title: str, labels: Sequence[str], default: int = 0) -> int:
    _title(title)
    for i, label in enumerate(labels, 1):
        ui.echo(f"  {i}) {label}")
    return click.prompt("  Choose", type=click.IntRange(1, len(labels)), default=default + 1, err=True) - 1


def _ask(title: str, check: Callable[[str], Any], label: str = "  >", default: str | None = None) -> Any:
    """Repeat until check() accepts the answer. check raises UsageError to explain what is wrong."""
    _title(title)
    while True:
        answer = click.prompt(label, default=default, err=True).strip()
        try:
            return check(answer)
        except UsageError as err:
            ui.echo(ui._style(f"  {err.message}", "red"))


def check_name(name: str, prefix: str, taken: set[str]) -> str:
    if prefix and not name.startswith(prefix):
        name = prefix + name
    # Brackets would make mdx create several VMs at once.
    if name == prefix or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
        raise UsageError("Use letters, digits, '-' and '_' only.")
    if name in taken:
        raise UsageError(f"'{name}' already exists.")
    return name


def read_public_key(path: str) -> str:
    """The key in a .pub file. Anything else, above all a private key, is never sent."""
    try:
        text = Path(path).expanduser().read_text().strip()
    except (OSError, UnicodeDecodeError):
        raise UsageError(f"Can't read {path}") from None
    if "PRIVATE KEY" in text:
        raise UsageError("That is a PRIVATE key. Choose the .pub file.")
    if not text.startswith(KEY_TYPES) or len(text.splitlines()) != 1:
        raise UsageError(f"{path} is not an SSH public key.")
    return text


def _ask_key() -> tuple[str, str]:
    found = []
    for path in sorted((Path.home() / ".ssh").glob("*.pub")):
        try:
            found.append((f"~/.ssh/{path.name}", read_public_key(str(path))))
        except UsageError:
            pass
    if found:
        i = _choose("SSH public key for login", [label for label, _ in found] + ["Another file"])
        if i < len(found):
            return found[i]
    else:
        ui.echo("\n  No public key in ~/.ssh. You can make one with: ssh-keygen -t ed25519")
    return _ask("Path of the public key (.pub)", lambda p: (p, read_public_key(p)))


def _newest_ubuntu(templates: list[dict[str, Any]]) -> int:
    def version(t: dict[str, Any]) -> list[int]:
        return [int(n) for n in re.findall(r"\d+", t.get("os_version") or "")] if "ubuntu" in (t.get("os_name") or "").lower() else []

    return max(range(len(templates)), key=lambda i: version(templates[i]))


def _unused_disk(client: MdxClient, project: str) -> int | None:
    try:
        return int(client.resources(project)["disk_size"]["unused"])
    except (MdxError, KeyError, TypeError, ValueError):
        return None


def ask(client: MdxClient, project: str, prefix: str, taken: set[str], name: str | None) -> tuple[dict[str, Any], list[tuple[str, str]], str | None]:
    """Returns (spec, summary lines, login user)."""
    # Fetch everything first, so that a failure doesn't throw answers away.
    templates = [t for t in client.catalogs(project) if t.get("type") == "template"]
    segments = client.segments(project)
    unused = _unused_disk(client, project)
    if not templates or not segments:
        raise UsageError("This project has no VM template or no network segment.")

    ui.echo("Create a VM. Press Enter to accept the default, Ctrl-C to cancel.")
    if name:
        name = check_name(name, prefix, taken)
    else:
        name = _ask("Name", lambda n: check_name(n, prefix, taken), label=f"  {prefix}" if prefix else "  >")

    t = templates[_choose("OS", [t["name"] for t in templates], _newest_ubuntu(templates))]

    kind = "gpu"
    if not t.get("gpu_required"):
        kind = ("cpu", "gpu")[_choose("Type", [
            f"CPU only  ({PACK_PER_HOUR['cpu']:g} points/hour per core)",
            f"GPU       ({PACK_PER_HOUR['gpu']:g} points/hour per GPU)",
        ])]
    if kind == "gpu":
        _title(f"Number of GPUs (each: {GPU_PACK})")
        low = default = 1
    else:
        low = max(1, math.ceil((t.get("lower_limit_memory") or 0) / CPU_PACK_GB))
        default = max(4, low)
        _title(f"CPU cores (each comes with {CPU_PACK_GB} GB of memory)")
    num = click.prompt("  >", type=click.IntRange(low, MAX_PACKS[kind]), default=default, err=True)

    min_disk = int(t.get("lower_limit_disk") or 1)
    if unused is not None and unused < min_disk:
        raise UsageError(f"This template needs {min_disk} GB of disk, but the project has only {unused} GB left.")
    _title("Disk size in GB" + (f" ({unused:,} GB left in the project)" if unused is not None else ""))
    disk = click.prompt("  >", type=click.IntRange(min_disk, unused), default=min_disk, err=True)

    segment = segments[0] if len(segments) == 1 else segments[_choose("Network", [s["name"] for s in segments])]

    key_label, key = _ask_key() if t.get("os_type") == "Linux" else ("", "")

    _title("Start the VM right after it is created?")
    power_on = click.confirm("  >", default=True, err=True)

    spec = {
        "vm_name": name, "project": project, "catalog": t["uuid"], "template_name": t["template_name"], "os_type": t["os_type"],
        "pack_type": kind, "pack_num": num, "disk_size": disk, "storage_network": "portgroup", "service_level": "spot",
        "network_adapters": [{"adapter_number": 1, "segment": segment["uuid"]}], "shared_key": key, "power_on": power_on, "nvlink": False,
    }
    size = f"{num} x ({GPU_PACK})" if kind == "gpu" else f"{num} cores, {num * CPU_PACK_GB:.1f} GB memory"
    summary = [
        ("Name", name), ("OS", t["name"]), (kind.upper(), size), ("Disk", f"{disk} GB"), ("SSH key", key_label),
        ("Start", "right after creation" if power_on else "later, with: mdx vm start"),
        ("Cost", f"{num * PACK_PER_HOUR[kind]:g} points/hour while running"),
        ("Note", "Spot VM: mdx may stop it when resources run short"),
    ]
    return spec, [(k, v) for k, v in summary if v], t.get("login_username")
