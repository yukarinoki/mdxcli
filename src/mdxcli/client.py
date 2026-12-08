"""Thin HTTP client for the mdx I REST API."""

from __future__ import annotations

import base64
import json
import sys
import time
from datetime import datetime
from typing import Any

import httpx

from . import config
from .errors import ApiError, AuthError, NotFoundError

# Tests replace this with httpx.MockTransport.
TRANSPORT: httpx.BaseTransport | None = None

VM_STATUSES = ("PowerON", "PowerOFF", "Deallocated", "Suspended", "NotFound", "Deploying", "Detached")
# mdx moves a stopped VM to Deallocated by itself after a few minutes (自動休止).
OFF_STATUSES = ("PowerOFF", "Deallocated")
PAGE_SIZE = 100  # the server caps page_size at 100


def _jwt_times(token: str) -> tuple[float | None, float | None]:
    """(issued, exp) from the JWT payload, without verifying it. (None, None) if not a JWT.

    mdx tokens only carry orig_iat, which may stay at the first login across refreshes.
    """
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        iat = claims.get("iat") or claims.get("orig_iat")
        return (float(iat) if iat else None, float(claims["exp"]) if "exp" in claims else None)
    except Exception:
        return None, None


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
        if resp.status_code == 401 and not self._refreshed_this_run:
            try:
                self.refresh()
            except AuthError:
                pass
            else:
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
        try:
            resp = self.http.post("/api/refresh/", json={"token": self.token}, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise ApiError(f"Token refresh failed: {exc}") from exc
        self._refreshed_this_run = True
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
        return _jwt_times(self.token)[1] if self.token else None

    def needs_refresh(self) -> bool:
        if not self.token or not self.settings.auto_refresh or self._refreshed_this_run:
            return False
        iat, exp = _jwt_times(self.token)
        now = time.time()
        if iat and self.token_saved_at:
            iat = max(iat, datetime.fromisoformat(self.token_saved_at).timestamp())
        if iat and exp and exp > iat:
            return now > iat + (exp - iat) / 2  # past half of the lifetime
        if self.settings.refresh_interval_min <= 0:
            return False
        if not self.token_saved_at:
            return False  # unknown age (fresh paste): don't rotate it blindly
        age = now - datetime.fromisoformat(self.token_saved_at).timestamp()
        return age > self.settings.refresh_interval_min * 60

    def maybe_refresh(self) -> None:
        if self.needs_refresh():
            try:
                self.refresh()
            except AuthError:
                pass  # the real request will report the auth error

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
