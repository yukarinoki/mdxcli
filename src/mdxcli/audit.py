"""Audit log: one JSON object per line in ~/.mdxcli/audit.log (SPEC.md §6)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

from . import config


def _path():
    return config.mdx_home() / "audit.log"


def record(**fields: Any) -> None:
    entry = {"ts": config.now_iso(), **fields}
    entry.pop("token", None)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with config.locked():
        with open(_path(), "a", encoding="utf-8") as fh:
            fh.write(line)


def parse_duration(text: str) -> timedelta:
    m = re.fullmatch(r"(\d+)([smhdw])", text.strip())
    if not m:
        raise ValueError(f"invalid duration: {text} (use e.g. 30m, 12h, 7d)")
    n, unit = int(m.group(1)), m.group(2)
    return timedelta(**{{"s": "seconds", "m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[unit]: n})


def read(since: str | None = None, vm: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
    path = _path()
    if not path.exists():
        return []
    cutoff = datetime.now().astimezone() - parse_duration(since) if since else None
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if cutoff and datetime.fromisoformat(e["ts"]) < cutoff:
            continue
        if vm and vm not in (e.get("vm_id"), e.get("vm_name")):
            continue
        out.append(e)
    return out[-limit:] if limit else out
