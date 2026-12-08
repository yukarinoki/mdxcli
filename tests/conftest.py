from __future__ import annotations

import json
import re

import httpx
import pytest
from click.testing import CliRunner

from mdxcli import cli as cli_mod
from mdxcli import client as client_mod
from mdxcli import safety, ui, vms

PROJECT = "11111111-1111-1111-1111-111111111111"
ORG = "22222222-2222-2222-2222-222222222222"


def vm_uuid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


class FakeMdx:
    """In-memory stand-in for the mdx REST API."""

    def __init__(self):
        self.vms = {
            vm_uuid(1): {"uuid": vm_uuid(1), "name": "shindo-gpu01", "status": "PowerON"},
            vm_uuid(2): {"uuid": vm_uuid(2), "name": "shindo-old", "status": "PowerOFF"},
            vm_uuid(3): {"uuid": vm_uuid(3), "name": "tanaka-exp", "status": "PowerON"},
            vm_uuid(4): {"uuid": vm_uuid(4), "name": "tanaka-off", "status": "PowerOFF"},
            vm_uuid(5): {"uuid": vm_uuid(5), "name": "dup", "status": "PowerOFF"},
            vm_uuid(6): {"uuid": vm_uuid(6), "name": "dup", "status": "PowerOFF"},
        }
        self.calls: list[tuple[str, str]] = []
        self.valid_tokens = {"tok"}
        self.max_page = 100
        self.refresh_ok = True
        self.task_status = "Completed"

    def mutations(self):
        return [c for c in self.calls if c[0] != "GET"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if path == "/api/refresh/":
            if json.loads(request.content)["token"] not in self.valid_tokens or not self.refresh_ok:
                return httpx.Response(400, json={"detail": "expired"})
            return httpx.Response(200, json={"token": "tok"})
        auth = request.headers.get("Authorization", "")
        if auth.removeprefix("JWT ") not in self.valid_tokens:
            return httpx.Response(401, json={"detail": "bad token"})
        if path == "/api/project/assigned/":
            return httpx.Response(200, json=[{"uuid": ORG, "name": "Org", "projects": [{"uuid": PROJECT, "name": "Lab"}]}])
        if path == f"/api/vm/project/{PROJECT}/":
            page = int(request.url.params.get("page", 1))
            size = min(int(request.url.params.get("page_size", 10)), self.max_page)
            items = list(self.vms.values())
            more = page * size < len(items)
            return httpx.Response(200, json={"count": len(items), "next": "http://next" if more else None,
                                             "results": items[(page - 1) * size:page * size]})
        if path == "/api/vm/deploy/":
            body = json.loads(request.content)
            self.vms[vm_uuid(99)] = {"uuid": vm_uuid(99), "name": body["vm_name"], "status": "PowerOFF"}
            return httpx.Response(202, json={"task_id": ["t2"]})
        m = re.fullmatch(r"/api/vm/([^/]+)/", path)
        if m and request.method == "GET":
            vm = self.vms.get(m.group(1))
            return httpx.Response(200, json=vm) if vm else httpx.Response(404)
        if path == f"/api/history/project/{PROJECT}/":
            return httpx.Response(200, json={"results": [{"uuid": "task-1", "type": "OVFエクスポート"}]})
        m = re.fullmatch(r"/api/history/vm/([^/]+)/", path)
        if m:
            return httpx.Response(200, json={"results": [{
                "type": "仮想マシン起動", "user_name": "someone@example.ac.jp",
                "start_datetime": "2026-12-01 10:22:00", "status": self.task_status}]})
        m = re.fullmatch(r"/api/vm/([^/]+)/(power_on|power_off|shutdown|reboot|destroy)/", path)
        if m:
            vm = self.vms[m.group(1)]
            action = m.group(2)
            if action == "power_on":
                vm["status"] = "PowerON"
            elif action in ("power_off", "shutdown"):
                vm["status"] = "PowerOFF"
            elif action == "destroy":
                del self.vms[m.group(1)]
            return httpx.Response(202, json={"task_id": ["t1"]})
        return httpx.Response(404)


@pytest.fixture
def fake(monkeypatch, tmp_path):
    api = FakeMdx()
    monkeypatch.setattr(client_mod, "TRANSPORT", httpx.MockTransport(api))
    monkeypatch.setattr(vms, "POLL_INTERVAL", 0)
    monkeypatch.setenv("MDX_HOME", str(tmp_path))
    for var in ("MDX_TOKEN", "MDX_PROFILE", "MDX_PROJECT", "MDX_ENDPOINT"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "config.toml").write_text(
        f'[default]\nproject = "{PROJECT}"\nuser = "shindo"\nowner_prefix = "shindo-"\n'
    )
    tok = tmp_path / "token"
    tok.write_text("tok\n")
    tok.chmod(0o600)
    return api


@pytest.fixture
def interactive(monkeypatch):
    """Pretend a human is at a terminal."""
    monkeypatch.setattr(ui, "is_interactive", lambda: True)
    monkeypatch.setattr(safety.ui, "is_interactive", lambda: True)


@pytest.fixture
def run():
    runner = CliRunner()

    def _run(*args, input=None, json=True):
        if json:
            args = ("--json", *args)
        result = runner.invoke(cli_mod.cli, list(args), input=input, catch_exceptions=True)
        # Map MdxError to its exit code the way main() does.
        exc = result.exception
        if exc is not None and hasattr(exc, "exit_code") and hasattr(exc, "to_dict"):
            result.exit_code = exc.exit_code
        return result

    return _run
