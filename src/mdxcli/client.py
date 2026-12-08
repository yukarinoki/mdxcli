"""Thin HTTP client for the mdx I REST API."""

from __future__ import annotations

import base64
import json
import sys
import time
from typing import Any

import httpx

from . import config
from .errors import ApiError, AuthError, MdxError, NotFoundError

# Tests replace this with httpx.MockTransport.
TRANSPORT: httpx.BaseTransport | None = None

VM_STATUSES = ("PowerON", "PowerOFF", "Deallocated", "Suspended", "NotFound", "Deploying", "Detached")
# PowerOFF still holds its CPUs and GPUs; Deallocated has released them. Both keep the disks.
# mdx moves a stopped spot VM to Deallocated by itself after a few minutes (自動休止).
OFF_STATUSES = ("PowerOFF", "Deallocated")
PAGE_SIZE = 100  # the server caps page_size at 100


def _jwt_exp(token: str) -> float | None:
    """Expiry (Unix time) from the JWT payload, without verifying it. None if not a JWT."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:
        return None


class MdxClient:
    def __init__(self, settings: config.Settings, debug: bool = False, token: str | None = None):
        self.settings = settings
        self.debug = debug
        cred = {"token": token, "source": "argument"} if token else config.read_credentials(settings.profile)
        self.token: str | None = cred.get("token")
        self.token_source: str | None = cred.get("source")
        self.token_saved_at: str | None = cred.get("token_saved_at")
        self.http = httpx.Client(base_url=settings.endpoint, timeout=60.0, transport=TRANSPORT)
        self._refreshed_this_run = False
        # Outcome of the automatic refresh: None (no request yet), not_needed, disabled, refreshed, failed
        self.refresh_status: str | None = None
        self._emails: dict[str, str] | None = None
        self.refresh_error: str | None = None

    # ---- low level -------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        if not self.token:
            raise AuthError(
                "No token configured. Issue a token on the mdx portal and run: mdx configure --token-only"
            )
        return {"Authorization": f"JWT {self.token}", "Accept": "application/json"}

    def _log(self, msg: str) -> None:
        if self.debug:
            print(f"[debug] {msg}", file=sys.stderr)

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        self._log(f"{method} {path} {kwargs.get('params') or ''}")
        try:
            resp = self.http.request(method, path, headers=self._headers(), **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(f"Request failed: {exc}") from exc
        self._log(f"-> {resp.status_code}")
        return resp

    def request(self, method: str, path: str, *, expect: tuple[int, ...] = (200,), **kwargs: Any) -> Any:
        self.maybe_refresh()
        resp = self._send(method, path, **kwargs)
        if resp.status_code == 401 and self.settings.auto_refresh and not self._refreshed_this_run:
            if self._auto_refresh():
                resp = self._send(method, path, **kwargs)
        if resp.status_code == 401:
            raise AuthError(
                "Token is invalid or expired. Issue a new token on the mdx portal and run: mdx configure --token-only"
            )
        if resp.status_code == 404:
            raise NotFoundError(f"Not found: {path}")
        if resp.status_code not in expect:
            raise ApiError(
                f"API returned HTTP {resp.status_code} for {method} {path}",
                {"status": resp.status_code, "body": _body(resp)},
            )
        return _body(resp)

    def get(self, path: str, **params: Any) -> Any:
        return self.request("GET", path, params=params or None)

    def post(self, path: str, body: dict[str, Any] | None = None, expect: tuple[int, ...] = (200, 201, 202)) -> Any:
        return self.request("POST", path, json=body or {}, expect=expect)

    # ---- token -----------------------------------------------------------

    def refresh(self) -> str:
        """POST /api/refresh/ and persist the new token."""
        if not self.token:
            raise AuthError("No token configured.")
        self._refreshed_this_run = True  # at most one attempt per run, even if it fails
        try:
            resp = self.http.post("/api/refresh/", json={"token": self.token}, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise ApiError(f"Token refresh failed: {exc}") from exc
        if resp.status_code != 200 or "token" not in (_body(resp) or {}):
            raise AuthError(
                "Token refresh failed. Issue a new token on the mdx portal and run: mdx configure --token-only"
            )
        self.token = config.clean_token(_body(resp)["token"])
        self.token_saved_at = config.now_iso()
        if not self.settings.token_from_env:
            config.write_token(self.settings.profile, self.token, self.token_saved_at)
        return self.token

    def token_expires_at(self) -> float | None:
        """Expiry (Unix time) written in the token itself, if any."""
        return _jwt_exp(self.token) if self.token else None

    def needs_refresh(self) -> bool:
        """True when less than refresh_below_min is left. A new token lasts 3 hours."""
        if not self.settings.auto_refresh or self._refreshed_this_run:
            return False
        exp = self.token_expires_at()
        return exp is not None and exp - time.time() <= self.settings.refresh_below_min * 60

    def maybe_refresh(self) -> None:
        if self.needs_refresh():
            self._auto_refresh()
        elif self.refresh_status is None:
            self.refresh_status = "not_needed" if self.settings.auto_refresh else "disabled"

    def _auto_refresh(self) -> bool:
        """Refresh without stopping the command: the current token may still work."""
        try:
            self.refresh()
        except MdxError as err:
            self.refresh_status, self.refresh_error = "failed", err.message
            return False
        self.refresh_status = "refreshed"
        return True

    # ---- endpoints -------------------------------------------------------

    def get_all(self, path: str) -> list[dict[str, Any]]:
        """Every page of a paginated list."""
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self.get(path, page=page, page_size=PAGE_SIZE)
            items += _results(data)
            if not isinstance(data, dict) or not data.get("next"):
                return items
            page += 1

    def projects(self) -> list[dict[str, Any]]:
        """Assigned projects. The API groups them by organization; flatten that."""
        out = []
        for item in _results(self.get("/api/project/assigned/")):
            if "projects" in item:
                out += [{**p, "organization": item.get("name")} for p in item["projects"]]
            else:
                out.append(item)
        return out

    def users(self, project: str) -> list[dict[str, Any]]:
        return self.get_all(f"/api/user/project/{project}/")

    def emails(self, project: str | None) -> dict[str, str]:
        """User ID -> email. Empty if the list is unavailable: callers then show the ID."""
        if self._emails is None:
            try:
                self._emails = {u["username"]: u["email"] for u in self.users(project) if u.get("username") and u.get("email")} if project else {}
            except MdxError:
                self._emails = {}
        return self._emails

    def segments(self, project: str) -> list[dict[str, Any]]:
        return _results(self.get(f"/api/segment/project/{project}/all/"))

    def dnats(self, project: str) -> list[dict[str, Any]]:
        return self.get_all(f"/api/dnat/project/{project}/")

    def assignable_ips(self, project: str) -> list[str]:
        """Global IP addresses that no DNAT uses."""
        return self.get(f"/api/global_ip/project/{project}/assignable/") or []

    def acls(self, segment: str) -> list[dict[str, Any]]:
        return self.get_all(f"/api/acl/segment/{segment}/")

    def resources(self, project: str) -> dict[str, Any]:
        """Allocated packs and disk, as {"used", "unused"}."""
        return self.get(f"/api/project/{project}/overview/resource/")

    def points(self, project: str) -> dict[str, Any]:
        """Every point purchase. This list has `count` but no `next`."""
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self.get(f"/api/project/{project}/point/", page=page, page_size=PAGE_SIZE)
            batch = _results(data)
            items += batch
            if not batch or len(items) >= data.get("count", 0):
                return {"last_consumed": data.get("lastConsumed"), "results": items}
            page += 1

    def vm_list(self, project: str) -> list[dict[str, Any]]:
        return self.get_all(f"/api/vm/project/{project}/")

    def vm_get(self, vm_id: str) -> dict[str, Any]:
        info = self.get(f"/api/vm/{vm_id}/")
        if isinstance(info, dict):
            info.setdefault("vm_id", vm_id)
        return info

    def vm_history(self, vm_id: str, limit: int = 20) -> list[dict[str, Any]]:
        return _results(self.get(f"/api/history/vm/{vm_id}/", page=1, page_size=limit))

    def recent_project_history(self, project: str) -> list[dict[str, Any]]:
        return _results(self.get(f"/api/history/project/{project}/", page=1, page_size=PAGE_SIZE))

    def power_on(self, vm_id: str, service_level: str = "spot") -> Any:
        return self.post(f"/api/vm/{vm_id}/power_on/", {"service_level": service_level})

    def power_off(self, vm_id: str) -> Any:
        return self.post(f"/api/vm/{vm_id}/power_off/")

    def shutdown(self, vm_id: str) -> Any:
        return self.post(f"/api/vm/{vm_id}/shutdown/")

    def deallocate(self, vm_id: str) -> Any:
        """Also works on a running VM: mdx shuts it down first."""
        return self.post(f"/api/vm/{vm_id}/deallocate/")

    def reboot(self, vm_id: str) -> Any:
        return self.post(f"/api/vm/{vm_id}/reboot/")

    def deploy(self, spec: dict[str, Any]) -> Any:
        return self.post("/api/vm/deploy/", spec)

    def clone(self, vm_id: str, spec: dict[str, Any]) -> Any:
        return self.post(f"/api/vm/{vm_id}/clone/", spec)

    def destroy(self, vm_id: str) -> Any:
        return self.post(f"/api/vm/{vm_id}/destroy/")

    def catalogs(self, project: str) -> list[dict[str, Any]]:
        return self.get_all(f"/api/catalog/project/{project}/")


def _body(resp: httpx.Response) -> Any:
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return resp.text


def _results(data: Any) -> list[dict[str, Any]]:
    """The API wraps lists as {"results": [...]} (paginated) or returns a bare list."""
    if isinstance(data, dict) and "results" in data:
        return list(data["results"])
    if isinstance(data, list):
        return data
    return [] if data is None else [data]
