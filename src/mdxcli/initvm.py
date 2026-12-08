"""Run the user's own setup script on a VM over SSH (SPEC.md §7.11).

The script runs detached from the connection, so losing the connection doesn't stop it.
Each run has an ID: connecting again with the same ID only follows the run, never repeats it.
"""

from __future__ import annotations

import shlex
import subprocess
import time
import uuid
from pathlib import Path

from . import config, ui
from .errors import ApiError, MdxError, UsageError

REMOTE_LOG = "~/.mdx-init/log"
FAILED = 3  # the script itself failed. 255 is ssh's own code for connection problems.
ATTEMPTS = 3
RETRY_INTERVAL = 10.0

TEMPLATE = """\
#!/usr/bin/env bash
# Setup of a new mdx VM. Edit this freely; it is run on the VM by `mdx vm init`.
# - Runs as the login user. Use sudo where needed.
# - Nobody can answer questions, so pass -y and the like.
# - It may be run again after a failure, so write steps that can be repeated.
# - Don't put passwords or tokens here, and don't reboot.
set -eux

# A new VM may still be updating itself, so wait up to 10 minutes for apt.
apt_get() { sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 "$@"; }

apt_get update
apt_get install -y git curl tmux htop

# uv (Python)
# curl -LsSf https://astral.sh/uv/install.sh | sh

# dotfiles
# [ -d ~/dotfiles ] || git clone https://github.com/YOU/dotfiles ~/dotfiles

# Docker
# apt_get install -y docker.io
# sudo usermod -aG docker "$USER"
"""

# $1 is the run ID, stdin is the script. No umask here: the user's script would inherit it.
REMOTE = r"""
d=$HOME/.mdx-init
mkdir -p "$d" && chmod 700 "$d" && cat >"$d/new" || exit 4
if [ "$(cat "$d/id" 2>/dev/null)" = "$1" ]; then
  :
elif [ -e "$d/lock" ] && ! flock -n "$d/lock" true; then
  echo "mdx: an earlier run is still going. Showing that one; your script was not started again."
else
  command -v flock >/dev/null && mv "$d/new" "$d/script" && rm -f "$d/status" && : >"$d/log" || exit 4
  setsid flock -n -o "$d/lock" sh -c 'cd; bash "$0/script"; echo $? >"$0/status"' "$d" >"$d/log" 2>&1 </dev/null &
  echo $! >"$d/pid"
  echo "$1" >"$d/id"
fi
tail -n +1 -f --pid="$(cat "$d/pid")" "$d/log"
s=$(cat "$d/status" 2>/dev/null || echo unknown)
[ "$s" = 0 ] && exit 0
echo "mdx: the script ended with exit status $s"
exit 3
"""


def default_path() -> Path:
    return config.mdx_home() / "init.sh"


def write_template() -> Path:
    path = default_path()
    config.atomic_write(path, TEMPLATE.encode(), mode=0o600)
    return path


def read(path: Path) -> bytes:
    try:
        data = path.read_bytes().replace(b"\r\n", b"\n")
    except OSError as e:
        raise UsageError(f"Can't read the init script {path}: {e.strerror}")
    if not data.strip():
        raise UsageError(f"The init script {path} is empty.")
    return data


def _ssh(args: list[str], script: bytes) -> int:
    # Output goes to stderr, so that stdout stays machine-readable.
    return subprocess.run(args, input=script, stdout=2).returncode


def run(command: list[str], script: bytes, name: str) -> None:
    """Run the script on the VM that `command` (an ssh command line) connects to, showing its output."""
    # accept-new: a new VM's host key is unknown, but a changed one is still refused.
    args = [command[0], "-T", "-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=15", *command[1:],
            f"sh -c {shlex.quote(REMOTE)} mdx-init {uuid.uuid4()}"]
    for attempt in range(1, ATTEMPTS + 1):
        code = _ssh(args, script)
        if code != 255 or attempt == ATTEMPTS:
            break
        ui.echo(ui._style("SSH failed or was cut off. Trying again; the script is not started twice.", "yellow"))
        time.sleep(RETRY_INTERVAL)
    if code == 0:
        return
    if code == FAILED:
        raise MdxError(f"The init script failed on '{name}'. The VM itself is fine. The log is in {REMOTE_LOG} on the VM. "
                       f"After fixing the script, run:  mdx vm init {name}")
    if code == 255:
        raise ApiError(f"Can't keep an SSH connection to '{name}'. If the script had started, it keeps running ({REMOTE_LOG} on the VM). "
                       f"If it never connected, check the user and key:  mdx vm ssh-configure {name} --user USER --key FILE")
    raise MdxError(f"Could not start the init script on '{name}' (exit code {code}). If the VM wants a new password first, log in once:  mdx vm login {name}")
