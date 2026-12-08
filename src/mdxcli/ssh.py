"""SSH access to your own VMs: ssh_config entries, DNAT and ACL (SPEC.md §7.10).

Only DNAT and ACL entries that mdx created (recorded in ssh.json) are ever changed or deleted.
"""

from __future__ import annotations

import ipaddress
import json
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

from . import config, ui, vms
from .client import MdxClient
from .errors import ApiError, MdxError, UsageError, WaitTimeout

MY_IP_URL = "https://checkip.amazonaws.com"  # answers with the caller's IPv4 address; nothing else is sent
POLL_INTERVAL = 10.0  # as often as the portal does
INCLUDE_NOTE = "# Added by mdxcli: SSH settings of your mdx VMs. Delete these two lines to undo."


# ---- what mdx knows about each VM -----------------------------------------------------


def _state_path() -> Path:
    return config.mdx_home() / "ssh.json"


def ssh_config_path() -> Path:
    return config.mdx_home() / "ssh_config"


def load() -> dict[str, dict[str, Any]]:
    """VM ID -> {name, host, user, identity_file, dnat, acls}."""
    path = _state_path()
    return json.loads(path.read_text()) if path.exists() else {}


def save(vm_id: str, **values: Any) -> dict[str, Any]:
    with config.locked():
        state = load()
        entry = state.setdefault(vm_id, {})
        entry.update(values)
        _write(state)
    return entry


def forget(vm_id: str) -> None:
    with config.locked():
        state = load()
        if state.pop(vm_id, None) is not None:
            _write(state)


def _write(state: dict[str, Any]) -> None:
    config.atomic_write(_state_path(), (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode(), mode=0o600)
    text = "# Written by mdxcli. Changes made here are lost.\n"
    for vm_id, e in state.items():
        if e.get("host"):
            names = " ".join(dict.fromkeys(alias(n) for n in (e.get("alias"), e["name"]) if n))
            text += f"\nHost {names}\n" + "".join(f"    {k} {v}\n" for k, v in options(vm_id, e))
    config.atomic_write(ssh_config_path(), text.encode(), mode=0o600)


def alias(name: str) -> str:
    """A VM name as an ssh host name. Wildcards and spaces would change the meaning of the file."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", name).lstrip("-") or "vm"


def check_user(user: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9._-]*", user):
        raise UsageError(f"Invalid login user: {user!r}")
    return user


def check_key(path: str) -> str:
    path = path.removesuffix(".pub")
    if re.search(r'["\n\r]', path) or not Path(path).expanduser().is_file():
        raise UsageError(f"No private key at {path}")
    return path


def options(vm_id: str, e: dict[str, Any]) -> list[tuple[str, str]]:
    out = [("HostName", e["host"]), ("User", e["user"])]
    if e.get("identity_file"):
        out.append(("IdentityFile", f'"{e["identity_file"]}"'))
    # Global IPs move between VMs. Remember the host key per VM, not per address.
    return out + [("HostKeyAlias", f"mdx-{vm_id}")]


def command(vm_id: str, e: dict[str, Any]) -> list[str]:
    """Works whether or not ~/.ssh/config includes our file."""
    args = ["ssh"]
    for k, v in options(vm_id, e):
        args += ["-o", f"{k}={v}"]
    return args + [alias(e["name"])]


# ---- the user's own ssh config -----------------------------------------------------------


def include_line() -> str:
    return f'Include "{ssh_config_path()}"'


def has_include(path: Path) -> bool:
    """True if the file includes ours for every host, i.e. before the first Host or Match."""
    if not path.exists():
        return False
    for line in path.read_text(errors="surrogateescape").splitlines():
        word, _, rest = line.strip().replace("=", " ", 1).partition(" ")
        if word.lower() in ("host", "match"):
            return False
        if word.lower() == "include" and str(ssh_config_path()) in [str(Path(p).expanduser()) for p in re.findall(r'"([^"]+)"|(\S+)', rest) for p in p if p]:
            return True
    return False


def add_include(path: Path) -> Path | None:
    """Put the Include line at the top; everything else stays as it is. Returns the backup."""
    real = path.resolve()  # keep a symlink (dotfiles) a symlink
    old, mode, backup = b"", 0o600, None
    if real.exists():
        old, mode = real.read_bytes(), real.stat().st_mode & 0o777
        backup = path.with_name(path.name + ".before-mdxcli")
        if not backup.exists():
            shutil.copy2(real, backup)
    if not ssh_config_path().exists():
        with config.locked():
            _write(load())
    config.atomic_write(real, f"{INCLUDE_NOTE}\n{include_line()}\n\n".encode() + old, mode=mode)
    return backup


def existing_host(name: str, path: Path) -> dict[str, str] | None:
    """Settings the user's own ssh config has for this name, or None."""
    if not path.exists():
        return None
    try:
        r = subprocess.run(["ssh", "-G", "-F", str(path), alias(name)], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    conf = dict(line.split(" ", 1) for line in r.stdout.splitlines() if " " in line)
    if conf.get("hostkeyalias", "").startswith("mdx-"):
        return None  # ours, through the Include line
    return conf if r.returncode == 0 and conf.get("hostname", alias(name)).lower() != alias(name).lower() else None


# ---- network --------------------------------------------------------------------------


def reachable(host: str, port: int = 22, timeout: float = 5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def my_ip() -> str:
    try:
        text = httpx.get(MY_IP_URL, timeout=10).text.strip()
        return str(ipaddress.IPv4Address(text))
    except (httpx.HTTPError, ValueError):
        raise ApiError("Could not find out your public IPv4 address. Pass it with --from ADDRESS.") from None


def private_ip(detail: dict[str, Any]) -> tuple[str, str] | None:
    """(address, segment name). Right after start the API puts a sentence where the address goes."""
    for net in detail.get("service_networks") or []:
        for ip in net.get("ipv4_address") or []:
            try:
                return str(ipaddress.IPv4Address(ip)), net["segment"]
            except ValueError:
                pass
    return None


def wait_private_ip(client: MdxClient, vm_id: str, sp: ui.Spinner, known_host: str | None = None, timeout: float = 900) -> tuple[str, str] | None:
    """None if known_host, the address used last time, answers first: then nothing has to be set up."""
    deadline = time.monotonic() + timeout
    while True:
        detail = client.vm_get(vm_id)
        found = private_ip(detail)
        if found:
            return found
        sp.note("OS is up" if vms.tools_running(detail) else "OS is booting")
        if known_host and reachable(known_host, timeout=3):
            return None
        if time.monotonic() >= deadline:
            raise WaitTimeout("The VM has no IP address yet. Try again in a few minutes.")
        time.sleep(POLL_INTERVAL)


def _has_port(ports: str, port: int) -> bool:
    for part in ports.split(","):
        low, _, high = part.strip().partition("-")
        if low.lower() == "any" or (low.isdigit() and int(low) <= port <= int(high or low)):
            return True
    return False


def allows(rule: dict[str, Any], src: ipaddress.IPv4Network, dst: str, port: int = 22) -> bool:
    try:
        rule_src = ipaddress.IPv4Network(f"{rule['src_address']}/{rule['src_mask']}", strict=False)
        rule_dst = ipaddress.IPv4Network(f"{rule['dst_address']}/{rule['dst_mask']}", strict=False)
    except ValueError:
        return False
    return (rule["protocol"] == "TCP" and src.subnet_of(rule_src) and ipaddress.IPv4Address(dst) in rule_dst
            and str(rule["src_port"]).lower() == "any" and _has_port(str(rule["dst_port"]), port))


ANYWHERE = ipaddress.IPv4Network("0.0.0.0/0")


def plan(client: MdxClient, project: str, entry: dict[str, Any], dst: str, segment_name: str, source: str | None) -> dict[str, Any]:
    """What has to change so that SSH from `source` (default: this machine) reaches dst. Reads only."""
    segment = next((s["uuid"] for s in client.segments(project) if s["name"] == segment_name), None)
    if not segment:
        raise ApiError(f"Network segment '{segment_name}' not found.")
    out: dict[str, Any] = {"segment": segment, "dst": dst, "dnat": None, "acl": None, "acl_remove": []}

    dnats = client.dnats(project)
    current = next((d for d in dnats if d["dst_address"] == dst), None)
    ours = entry.get("dnat")
    ours = ours and next((d for d in dnats if d["uuid"] == ours["uuid"] and d["dst_address"] == ours["dst_address"]), None)
    if current:
        out["host"] = current["pool_address"]
    elif ours:  # the VM got another private address
        out["host"] = ours["pool_address"]
        out["dnat"] = {"action": "update", "uuid": ours["uuid"]}
    else:
        free = client.assignable_ips(project)
        if not free:
            raise UsageError("No free global IP address in this project. More can be requested on the mdx portal (Project > edit); they are free of charge.")
        out["host"] = free[0]
        out["dnat"] = {"action": "create"}

    rules = client.acls(segment)
    out["open_to_anyone"] = any(allows(r, ANYWHERE, dst) for r in rules)
    recorded = {a["uuid"]: a for a in entry.get("acls", [])}
    mine = [r for r in rules if r["uuid"] in recorded and all(r[k] == recorded[r["uuid"]][k] for k in ("src_address", "src_mask", "dst_address"))]
    if out["open_to_anyone"]:
        out["source"] = "0.0.0.0/0"
    else:
        try:
            src = ipaddress.IPv4Network(source or my_ip(), strict=False)
        except ValueError:
            raise UsageError(f"Invalid address for --from: {source}") from None
        out["source"] = str(src)
        if not any(allows(r, src, dst) for r in rules):
            out["acl"] = {"segment": segment, "protocol": "TCP", "src_address": str(src.network_address), "src_mask": str(src.prefixlen),
                          "src_port": "Any", "dst_address": dst, "dst_mask": "32", "dst_port": "22"}
    # Rules for an address the VM no longer has could open someone else's VM.
    out["acl_remove"] = [r for r in mine if r["dst_address"] != dst or out["acl"]]
    out["changes"] = bool(out["dnat"] or out["acl"] or out["acl_remove"])
    return out


def _new_tasks(client: MdxClient, project: str, known: set[str], host: str) -> dict[str, dict[str, Any]]:
    """The DNAT and ACL tasks that appeared since `known`. Other people's DNAT tasks are left out."""
    out = {}
    for h in client.recent_project_history(project):
        kind = str(h.get("type"))
        if h["uuid"] in known or kind.endswith("削除"):
            continue
        if kind.startswith("DNAT") and h.get("object_name") == host:
            out["Global IP"] = h
        elif kind.startswith("ACL"):
            out["ACL"] = h  # the list is newest first, so this ends with the oldest: ours
    return out


def _wait_tasks(client: MdxClient, project: str, known: set[str], host: str, expected: int, sp: ui.Spinner, timeout: float = 900) -> None:
    deadline = time.monotonic() + timeout
    polls = 0
    while True:
        tasks = _new_tasks(client, project, known, host)
        failed = [f"{name}: {t.get('error_message') or 'no reason given'}" for name, t in tasks.items() if t.get("status") == "Failed"]
        if failed:
            raise ApiError(f"mdx could not apply the change. {'; '.join(failed)}")
        if all(t.get("status") == "Completed" for t in tasks.values()) and (len(tasks) >= expected or polls >= 3):
            return
        # No percentage: mdx reports 20% for these from start to finish.
        sp.note("  ".join(f"{name} {'✔' if t.get('status') == 'Completed' else '…'}" for name, t in tasks.items()))
        if time.monotonic() >= deadline:
            raise WaitTimeout("The network change is still being applied. Try again in a few minutes.")
        polls += 1
        time.sleep(POLL_INTERVAL)


def apply(client: MdxClient, project: str, vm_id: str, p: dict[str, Any], record: Any) -> None:
    """Carry out a plan: send every request first, then wait once, because each takes mdx 2 to 3 minutes.

    Everything created is recorded before waiting, so it can always be cleaned up.
    """
    known = {h["uuid"] for h in client.recent_project_history(project)}
    with ui.Spinner("Setting up the network (about 2 min)", keep=True) as sp:
        if p["dnat"]:
            _send_dnat(client, project, vm_id, p, record)
        if p["acl"]:
            _send_acl(client, vm_id, p, record)
        for rule in p["acl_remove"]:
            try:
                _delete_acl(client, vm_id, rule, record)
            except MdxError:
                pass  # still recorded: the next run or --remove tries again
        _wait_tasks(client, project, known, p["host"], bool(p["dnat"]) + bool(p["acl"]), sp)


def _send_dnat(client: MdxClient, project: str, vm_id: str, p: dict[str, Any], record: Any) -> None:
    body = {"pool_address": p["host"], "segment": p["segment"], "dst_address": p["dst"]}
    if p["dnat"]["action"] == "update":
        uuid = p["dnat"]["uuid"]
        client.request("PUT", f"/api/dnat/{uuid}/", json=body, expect=(200, 202))
    else:
        client.post("/api/dnat/", body)
        uuid = next((d["uuid"] for d in client.dnats(project) if d["pool_address"] == p["host"] and d["dst_address"] == p["dst"]), None)
        if not uuid:
            raise ApiError(f"The DNAT for {p['host']} was requested but is not listed. Check the mdx portal.")
    save(vm_id, dnat={"uuid": uuid, "pool_address": p["host"], "dst_address": p["dst"]})
    record(f"dnat {p['dnat']['action']}", dnat={"uuid": uuid, **body})


def _send_acl(client: MdxClient, vm_id: str, p: dict[str, Any], record: Any) -> None:
    known = {r["uuid"] for r in client.acls(p["segment"])}
    client.post("/api/acl/", p["acl"])
    new = next((r for r in client.acls(p["segment"]) if r["uuid"] not in known and all(str(r[k]) == v for k, v in p["acl"].items() if k != "segment")), None)
    if not new:
        raise ApiError("The ACL rule was requested but is not listed. Check the mdx portal.")
    save(vm_id, acls=load().get(vm_id, {}).get("acls", []) + [new])
    record("acl create", acl=new)


def _delete_acl(client: MdxClient, vm_id: str, rule: dict[str, Any], record: Any) -> None:
    client.request("DELETE", f"/api/acl/{rule['uuid']}/", expect=(200, 202, 204))
    save(vm_id, acls=[a for a in load().get(vm_id, {}).get("acls", []) if a["uuid"] != rule["uuid"]])
    record("acl delete", acl=rule)


def cleanup(client: MdxClient, project: str, vm_id: str, log: Any, record: Any, keep_login: bool = False) -> list[str]:
    """Remove the DNAT, ACL rules and ssh settings that mdx made for a VM. Returns what could not be removed.

    keep_login: the VM will be used again, so remember its login user and key.

    Only sends the requests: mdx needs minutes to finish, and nobody has to wait for that.
    """
    entry, problems = load().get(vm_id), []
    if not entry:
        return problems
    if entry.get("dnat"):
        ours = entry["dnat"]
        try:
            # Someone may have pointed it at another VM since then. Then it is no longer ours.
            if any(d["uuid"] == ours["uuid"] and d["dst_address"] == ours["dst_address"] for d in client.dnats(project)):
                log(f"Releasing the global IP {ours['pool_address']}...")
                client.request("DELETE", f"/api/dnat/{ours['uuid']}/", expect=(200, 202, 204))
                record("dnat delete", dnat=ours)
            save(vm_id, dnat=None)
        except MdxError as err:
            problems.append(f"DNAT {ours['pool_address']}: {err.message}")
    if entry.get("acls"):
        try:
            rules = {r["uuid"]: r for s in client.segments(project) for r in client.acls(s["uuid"])}
            for a in entry["acls"]:
                r = rules.get(a["uuid"])
                if r and all(r[k] == a[k] for k in ("src_address", "src_mask", "dst_address", "dst_mask", "dst_port")):
                    log(f"Removing the ACL rule for {a['src_address']}/{a['src_mask']}...")
                    _delete_acl(client, vm_id, a, record)
        except MdxError as err:
            problems.append(f"ACL: {err.message}")
    if problems:
        save(vm_id, host=None)  # keep the IDs, so that cleaning up can be tried again
    elif keep_login:
        save(vm_id, host=None, acls=[])
    else:
        forget(vm_id)
    return problems
