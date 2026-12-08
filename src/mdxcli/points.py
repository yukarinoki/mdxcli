"""How fast the project uses points, and how long they last (SPEC.md §7.2)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .client import MdxClient

# FY2026 prices: https://mdx.jp/mdx1/p/guide/charge (not available from the API; check every April)
PACK_PER_HOUR = {"cpu": 0.1, "gpu": 50.0}
DISK_GB_PER_DAY = 0.03

JST = timezone(timedelta(hours=9))  # the API uses JST without saying so


def parse(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=JST)


def normalize(p: dict[str, Any], now: datetime) -> dict[str, Any]:
    remaining = float(p["remaining_points"])
    return {"id": p["point_id"], "purchased": float(p["purchase_points"]), "used": float(p["used_points"]), "remaining": remaining,
            "expires_at": p["expiration_date"], "usable": remaining > 0 and parse(p["expiration_date"]) >= now}


def current_rate(client: MdxClient, project: str, running_ids: list[str]) -> dict[str, Any] | None:
    """Points per hour right now. None for dedicated-node projects, which are priced differently."""
    res = client.resources(project)
    if "cpu_pack" not in res or "gpu_pack" not in res:
        return None
    packs = {"cpu": 0, "gpu": 0}
    for vm_id in running_ids:
        vm = client.vm_get(vm_id)
        packs[vm["pack_type"]] += int(vm["pack_num"])
    out: dict[str, Any] = {}
    for kind, price in PACK_PER_HOUR.items():
        # Packs reserved for guaranteed VMs are charged on top of the running ones.
        reserved = _total(res[f"{kind}_pack"])
        out[kind] = {"running_packs": packs[kind], "reserved_packs": reserved, "per_hour": round((packs[kind] + reserved) * price, 2)}
    disk = _total(res["disk_size"])
    out["disk"] = {"allocated_gb": disk, "per_hour": round(disk * DISK_GB_PER_DAY / 24, 2)}
    out["per_hour"] = round(sum(v["per_hour"] for v in out.values()), 2)
    return out


def _total(x: dict[str, Any]) -> float:
    return float(x["used"]) + float(x["unused"])


def runs_out(usable: list[dict[str, Any]], per_hour: float, start: datetime) -> tuple[datetime, bool]:
    """(when the points are gone, whether some expire unused). Points that expire first are used first."""
    t, wasted = start, False
    for p in sorted(usable, key=lambda p: p["expires_at"]):
        expires = parse(p["expires_at"])
        # Compare in hours: an almost idle project would overflow datetime.
        if per_hour <= 0 or p["remaining"] / per_hour > (expires - t).total_seconds() / 3600:
            t, wasted = max(t, expires), True
        else:
            t += timedelta(hours=p["remaining"] / per_hour)
    return t, wasted
