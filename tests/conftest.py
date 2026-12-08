from __future__ import annotations

import json
import re

import httpx
import pytest
from click.testing import CliRunner

from mdxcli import cli as cli_mod
from mdxcli import client as client_mod
from mdxcli import safety, ssh, ui, vms

PROJECT = "11111111-1111-1111-1111-111111111111"
ORG = "22222222-2222-2222-2222-222222222222"


def vm_uuid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


class FakeMdx:
    """In-memory stand-in for the mdx REST API."""

    def __init__(self):
        self.vms = {
            vm_uuid(1): {"uuid": vm_uuid(1), "name": "shindo-gpu01", "status": "PowerON", "pack_type": "gpu", "pack_num": 2,
                         "service_networks": [{"segment": "Lab network", "ipv4_address": ["10.0.0.1"]}]},
            vm_uuid(2): {"uuid": vm_uuid(2), "name": "shindo-old", "status": "PowerOFF"},
            vm_uuid(3): {"uuid": vm_uuid(3), "name": "tanaka-exp", "status": "PowerON", "pack_type": "cpu", "pack_num": 20},
            vm_uuid(4): {"uuid": vm_uuid(4), "name": "tanaka-off", "status": "PowerOFF"},
            vm_uuid(5): {"uuid": vm_uuid(5), "name": "dup", "status": "PowerOFF"},
            vm_uuid(6): {"uuid": vm_uuid(6), "name": "dup", "status": "PowerOFF"},
        }
        self.calls: list[tuple[str, str]] = []
        self.valid_tokens = {"tok"}
        self.max_page = 100
        self.refresh_ok = True
        self.users_ok = True
        self.resources = {"type": "通常", "cpu_pack": {"used": 0, "unused": 10}, "gpu_pack": {"used": 0, "unused": 0},
                          "disk_size": {"used": 700.0, "unused": 100.0}}
        self.points = [
            {"point_id": pid, "purchase_points": "1000.00", "used_points": used, "remaining_points": left, "expiration_date": f"{exp} 23:59:59"}
            for pid, used, left, exp in (("live", "250.50", "749.50", "2999-03-31"), ("used-up", "1000.00", "0.00", "2999-03-31"),
                                         ("expired", "400.00", "600.00", "2020-03-31"))]
        self.deploy_polls = 0
        self.free_ips = ["198.51.100.1"]
        self.dnats = [{"uuid": "dnat-tanaka", "pool_address": "198.51.100.9", "segment": "Lab network", "dst_address": "10.0.0.3"}]
        self.acls = [{"uuid": "acl-tanaka", "protocol": "TCP", "src_address": "0.0.0.0", "src_mask": "0", "src_port": "Any",
                      "dst_address": "10.0.0.3", "dst_mask": "32", "dst_port": "22"}]
        self.net_tasks: list[dict] = []
        self.net_status = "Completed"
        self.deploy_fails = False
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
        if path == f"/api/user/project/{PROJECT}/":
            if not self.users_ok:
                return httpx.Response(403, json={"detail": "no"})
            return httpx.Response(200, json={"count": 2, "results": [
                {"username": "someone@example.ac.jp", "email": "tanaka@lab.example", "is_project_admin": True, "is_locked": False, "auth": "学認"},
                {"username": "0001@example.ac.jp", "email": "shindo@lab.example", "is_project_admin": False, "is_locked": False, "auth": "学認"}]})
        if path == f"/api/catalog/project/{PROJECT}/":
            base = {"type": "template", "os_type": "Linux", "lower_limit_memory": 4, "lower_limit_disk": 40, "gpu_required": False, "login_username": "mdx-user"}
            return httpx.Response(200, json={"results": [
                {**base, "uuid": "c-22", "name": "Ubuntu 22.04", "template_name": "t-22", "os_name": "Ubuntu Server", "os_version": "22.04.5 LTS"},
                {**base, "uuid": "c-24", "name": "Ubuntu 24.04", "template_name": "t-24", "os_name": "Ubuntu Server", "os_version": "24.04.5 LTS"},
                {"uuid": "c-iso", "name": "ISO_image", "type": "create"}]})
        if path == f"/api/segment/project/{PROJECT}/all/":
            return httpx.Response(200, json=[{"uuid": "seg-1", "name": "Lab network", "default": True}])
        if path == f"/api/project/{PROJECT}/overview/resource/":
            return httpx.Response(200, json=self.resources) if self.resources else httpx.Response(500)
        if path == f"/api/project/{PROJECT}/point/":
            page, size = int(request.url.params["page"]), min(int(request.url.params["page_size"]), self.max_page)
            return httpx.Response(200, json={"lastConsumed": "2026-12-08 15:00", "count": len(self.points),
                                             "results": self.points[(page - 1) * size:page * size]})
        if path == f"/api/vm/project/{PROJECT}/":
            if vm_uuid(99) in self.vms:  # creation finishes after a few polls
                self.deploy_polls -= 1
                if self.deploy_polls < 0:
                    if self.deploy_fails:
                        del self.vms[vm_uuid(99)]
                    else:
                        self.vms[vm_uuid(99)]["status"] = "PowerOFF"
            page = int(request.url.params.get("page", 1))
            size = min(int(request.url.params.get("page_size", 10)), self.max_page)
            items = list(self.vms.values())
            more = page * size < len(items)
            return httpx.Response(200, json={"count": len(items), "next": "http://next" if more else None,
                                             "results": items[(page - 1) * size:page * size]})
        if path == "/api/vm/deploy/":
            self.deployed = body = json.loads(request.content)
            self.vms[vm_uuid(99)] = {"uuid": vm_uuid(99), "name": body["vm_name"], "status": "Deploying"}
            self.deploy_polls = 2
            return httpx.Response(202, json={"task_id": ["t2"]})
        m = re.fullmatch(r"/api/vm/([^/]+)/", path)
        if m and request.method == "GET":
            vm = self.vms.get(m.group(1))
            return httpx.Response(200, json=vm) if vm else httpx.Response(404)
        if path == f"/api/history/project/{PROJECT}/":
            return httpx.Response(200, json={"results": self.net_tasks[::-1] + [{"uuid": "task-1", "type": "OVFエクスポート"}]})
        if path == f"/api/dnat/project/{PROJECT}/":
            return httpx.Response(200, json={"results": self.dnats})
        if path == f"/api/global_ip/project/{PROJECT}/assignable/":
            return httpx.Response(200, json=self.free_ips)
        if path == "/api/acl/segment/seg-1/":
            return httpx.Response(200, json={"results": self.acls})
        m = re.fullmatch(r"/api/(dnat|acl)/(?:([^/]+)/)?", path)
        if m and request.method != "GET":
            items = self.dnats if m.group(1) == "dnat" else self.acls
            verb = {"POST": "作成", "PUT": "編集", "DELETE": "削除"}[request.method]
            self.net_tasks.append({"uuid": f"net-{len(self.calls)}", "type": f"{m.group(1).upper()}の{verb}", "status": self.net_status, "progress": 20,
                                   "object_name": json.loads(request.content).get("pool_address") if request.content else None, "error_message": "boom"})
            if request.method == "POST":
                body = json.loads(request.content)
                assert body["segment"] == "seg-1"
                items.append({**body, "uuid": f"{m.group(1)}-{len(self.calls)}"})
                if m.group(1) == "dnat":
                    self.free_ips.remove(body["pool_address"])
                return httpx.Response(201)
            item = next(i for i in items if i["uuid"] == m.group(2))
            if request.method == "PUT":
                item.update(json.loads(request.content))
                return httpx.Response(200)
            items.remove(item)
            return httpx.Response(204)
        m = re.fullmatch(r"/api/history/vm/([^/]+)/", path)
        if m:
            return httpx.Response(200, json={"results": [{
                "type": "仮想マシン起動", "user_name": "someone@example.ac.jp",
                "start_datetime": "2026-12-01 10:22:00", "status": self.task_status}]})
        m = re.fullmatch(r"/api/vm/([^/]+)/(power_on|power_off|shutdown|reboot|destroy|deallocate)/", path)
        if m:
            vm = self.vms[m.group(1)]
            action = m.group(2)
            if action == "power_on":
                vm["status"] = "PowerON"
            elif action in ("power_off", "shutdown"):
                vm["status"] = "PowerOFF"
            elif action == "deallocate":
                vm["status"] = "Deallocated"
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
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # never touch the real ~/.ssh
    (tmp_path / "home" / ".ssh").mkdir(parents=True)
    monkeypatch.setattr(ssh, "POLL_INTERVAL", 0)
    monkeypatch.setattr(ssh, "my_ip", lambda: "203.0.113.5")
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
