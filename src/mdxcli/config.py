"""Configuration and credentials (SPEC.md §2)."""

from __future__ import annotations

import contextlib
import fcntl
import getpass
import os
import stat
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

import tomli_w

DEFAULT_ENDPOINT = "https://oprpl.mdx.jp"
CONFIG_KEYS = ("endpoint", "project", "user", "owner_prefix", "refresh_below_min", "auto_refresh", "ssh_config")


def mdx_home() -> Path:
    return Path(os.environ.get("MDX_HOME", Path.home() / ".mdxcli")).expanduser()


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@contextlib.contextmanager
def locked() -> Iterator[None]:
    """Exclusive lock for every write under MDX_HOME."""
    home = mdx_home()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(home / ".lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def _section(doc: dict[str, Any], profile: str) -> dict[str, Any]:
    if profile == "default":
        return doc.get("default", {})
    return doc.get("profile", {}).get(profile, {})


def _set_section(doc: dict[str, Any], profile: str, values: dict[str, Any]) -> None:
    if profile == "default":
        doc["default"] = values
    else:
        doc.setdefault("profile", {})[profile] = values


@dataclass
class Settings:
    profile: str
    endpoint: str
    project: str | None
    user: str
    owner_prefix: str
    refresh_below_min: int
    auto_refresh: bool
    token_from_env: bool
    ssh_config: str = "~/.ssh/config"


def load_settings(
    profile: str | None = None,
    project: str | None = None,
    endpoint: str | None = None,
) -> Settings:
    """Resolve settings: CLI option > env var > config file > default (SPEC.md §2.4)."""
    profile = profile or os.environ.get("MDX_PROFILE") or "default"
    conf = _section(_read_toml(mdx_home() / "config.toml"), profile)
    user = conf.get("user") or getpass.getuser()

    def pick(cli: Any, env: str, key: str, default: Any) -> Any:
        if cli is not None:
            return cli
        if os.environ.get(env):
            return os.environ[env]
        if key in conf:
            return conf[key]
        return default

    return Settings(
        profile=profile,
        endpoint=pick(endpoint, "MDX_ENDPOINT", "endpoint", DEFAULT_ENDPOINT).rstrip("/"),
        project=pick(project, "MDX_PROJECT", "project", None),
        user=user,
        owner_prefix=conf.get("owner_prefix", f"{user}-"),
        refresh_below_min=int(conf.get("refresh_below_min", 120)),
        auto_refresh=bool(conf.get("auto_refresh", True)),
        token_from_env=bool(os.environ.get("MDX_TOKEN")),
        ssh_config=conf.get("ssh_config", "~/.ssh/config"),
    )


def read_config(profile: str) -> dict[str, Any]:
    return dict(_section(_read_toml(mdx_home() / "config.toml"), profile))


def write_config(profile: str, values: dict[str, Any]) -> None:
    path = mdx_home() / "config.toml"
    with locked():
        doc = _read_toml(path)
        _set_section(doc, profile, values)
        atomic_write(path, tomli_w.dumps(doc).encode())


# ---- credentials ---------------------------------------------------------


def clean_token(raw: str) -> str:
    token = raw.strip()
    if token.upper().startswith("JWT "):
        token = token[4:].strip()
    return token


def _warn_permissions(path: Path) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        print(f"warning: {path} is accessible by other users (mode {oct(mode)}); run: chmod 600 {path}", file=sys.stderr)


def read_credentials(profile: str) -> dict[str, Any]:
    """Token from MDX_TOKEN, credentials.toml, or the plain ~/.mdxcli/token file (in that order)."""
    if os.environ.get("MDX_TOKEN"):
        return {"token": clean_token(os.environ["MDX_TOKEN"]), "token_saved_at": None, "source": "env"}
    path = mdx_home() / "credentials.toml"
    if path.exists():
        _warn_permissions(path)
        cred = _section(_read_toml(path), profile)
        if cred.get("token"):
            # Files written before the rename call it refreshed_at.
            saved_at = cred.get("token_saved_at") or cred.get("refreshed_at")
            return {"token": cred["token"], "token_saved_at": saved_at, "source": "credentials"}
    plain = mdx_home() / "token"
    if profile == "default" and plain.exists():
        _warn_permissions(plain)
        token = clean_token(plain.read_text())
        if token:
            return {"token": token, "token_saved_at": None, "source": "token_file"}
    return {}


def write_token(profile: str, token: str, token_saved_at: str | None = None) -> None:
    path = mdx_home() / "credentials.toml"
    with locked():
        doc = _read_toml(path)
        _set_section(doc, profile, {"token": token, "token_saved_at": token_saved_at or now_iso()})
        atomic_write(path, tomli_w.dumps(doc).encode(), mode=0o600)


def mask_token(token: str | None) -> str | None:
    if not token:
        return None
    if len(token) <= 12:
        return "****"
    return f"{token[:4]}***{token[-4:]}"
