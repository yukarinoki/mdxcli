from __future__ import annotations

import json

import pytest

from conftest import PROJECT, vm_uuid

from mdxcli import audit
from mdxcli import cli as cli_mod


def out(result):
    return json.loads(result.stdout)


# ---- read --------------------------------------------------------------


def test_list_defaults_to_mine_with_project_summary(fake, run):
    r = run("vm", "list")
    assert r.exit_code == 0, r.output
    data = out(r)
    assert {v["name"] for v in data["vms"]} == {"shindo-gpu01", "shindo-old"}
    assert data["summary"]["project_total"] == 6
    assert data["summary"]["project_running"] == 2
    assert data["summary"]["mine_total"] == 2
    assert data["summary"]["mine_running"] == 1


def test_list_all_and_status_filter_do_not_change_summary(fake, run):
    data = out(run("vm", "list", "--all", "--status", "PowerON"))
    assert {v["name"] for v in data["vms"]} == {"shindo-gpu01", "tanaka-exp"}
    assert data["summary"]["project_total"] == 6
    tanaka = next(v for v in data["vms"] if v["name"] == "tanaka-exp")
    assert tanaka["owner"] == "unknown"


def test_ambiguous_name_is_usage_error(fake, run):
    r = run("vm", "describe", "dup")
    assert r.exit_code == 2
    assert {c["id"] for c in r.exception.details["candidates"]} == {vm_uuid(5), vm_uuid(6)}


def test_missing_vm_is_not_found(fake, run):
    assert run("vm", "describe", "nope").exit_code == 4


def test_bad_token_is_auth_error(fake, run):
    fake.valid_tokens = set()
    assert run("project", "list").exit_code == 3


# ---- power: own VM ------------------------------------------------------


def test_own_vm_needs_yes_when_not_interactive(fake, run):
    r = run("vm", "shutdown", "shindo-gpu01")
    assert r.exit_code == 11
    assert fake.mutations() == []


def test_own_vm_with_yes(fake, run):
    r = run("vm", "shutdown", "shindo-gpu01", "--yes", "--wait")
    assert r.exit_code == 0, r.output
    assert out(r)["status_after"] == "PowerOFF"
    assert ("POST", f"/api/vm/{vm_uuid(1)}/shutdown/") in fake.mutations()


def test_dry_run_calls_no_mutation(fake, run):
    r = run("vm", "shutdown", "shindo-gpu01", "--dry-run")
    assert r.exit_code == 0
    assert out(r)["dry_run"] is True
    assert fake.mutations() == []
    assert audit.read()[-1]["result"] == "dry_run"


def test_start_already_running_is_noop(fake, run):
    r = run("vm", "start", "shindo-gpu01", "--yes")
    assert r.exit_code == 0
    assert out(r)["changed"] is False
    assert fake.mutations() == []


def test_interactive_confirm_no_aborts(fake, run, interactive):
    r = run("vm", "stop", "shindo-gpu01", input="n\n")
    assert r.exit_code == 0
    assert fake.mutations() == []
    assert audit.read()[-1]["result"] == "aborted"


# ---- power: someone else's VM --------------------------------------------


def test_not_mine_refused_even_with_yes(fake, run):
    r = run("vm", "shutdown", "tanaka-exp", "--yes")
    assert r.exit_code == 10
    assert fake.mutations() == []
    assert audit.read()[-1]["result"] == "refused"


def test_not_mine_flag_requires_terminal(fake, run):
    r = run("vm", "shutdown", "tanaka-exp", "--i-know-this-is-not-mine", "--yes")
    assert r.exit_code == 11
    assert fake.mutations() == []


def test_not_mine_interactive_wrong_name_aborts(fake, run, interactive):
    r = run("vm", "shutdown", "tanaka-exp", "--i-know-this-is-not-mine", input="tanaka\n")
    assert r.exit_code == 0
    assert fake.mutations() == []


def test_not_mine_interactive_name_and_reason(fake, run, interactive):
    r = run("vm", "shutdown", "tanaka-exp", "--i-know-this-is-not-mine", input="tanaka-exp\nidle 3 days\n")
    assert r.exit_code == 0, r.output
    assert ("POST", f"/api/vm/{vm_uuid(3)}/shutdown/") in fake.mutations()
    entry = audit.read()[-1]
    assert entry["forced_not_mine"] is True
    assert entry["reason"] == "idle 3 days"


# ---- destroy --------------------------------------------------------------


def test_destroy_own_requires_terminal(fake, run):
    assert run("vm", "destroy", "shindo-old").exit_code == 11
    assert fake.mutations() == []


def test_destroy_powered_on_refused(fake, run, interactive):
    assert run("vm", "destroy", "shindo-gpu01", input="shindo-gpu01\n").exit_code == 10
    assert fake.mutations() == []


def test_destroy_own_with_name(fake, run, interactive):
    r = run("vm", "destroy", "shindo-old", input="shindo-old\n")
    assert r.exit_code == 0, r.output
    assert vm_uuid(2) not in fake.vms


def test_destroy_not_mine_without_flag_refused(fake, run, interactive):
    assert run("vm", "destroy", "tanaka-off", input="tanaka-off\n").exit_code == 10
    assert vm_uuid(4) in fake.vms


def test_destroy_not_mine_needs_delete_word(fake, run, interactive):
    r = run("vm", "destroy", "tanaka-off", "--i-know-this-is-not-mine", input="tanaka-off\ncleanup\nyes\n")
    assert r.exit_code == 0
    assert vm_uuid(4) in fake.vms
    r = run("vm", "destroy", "tanaka-off", "--i-know-this-is-not-mine", input="tanaka-off\ncleanup\ndelete\n")
    assert r.exit_code == 0, r.output
    assert vm_uuid(4) not in fake.vms


# ---- ownership --------------------------------------------------------------


def test_adopt_requires_terminal(fake, run):
    assert run("vm", "adopt", "tanaka-exp").exit_code == 11


def test_adopt_then_operate(fake, run, interactive):
    assert run("vm", "adopt", "tanaka-exp", input="y\n").exit_code == 0
    r = run("vm", "shutdown", "tanaka-exp", "--yes")
    assert r.exit_code == 0, r.output


def test_disown_overrides_prefix(fake, run):
    assert run("vm", "disown", "shindo-gpu01").exit_code == 0
    assert run("vm", "shutdown", "shindo-gpu01", "--yes").exit_code == 10


def test_create_registers_vm(fake, run, tmp_path):
    spec = tmp_path / "spec.yaml"
    spec.write_text("vm_name: anything-new\npack_type: cpu\n")
    r = run("vm", "create", "--spec", str(spec), "--yes", "--wait")
    assert r.exit_code == 0, r.output
    assert out(r)["id"] == vm_uuid(99)
    assert out(r)["status_after"] == "PowerOFF"  # waited past Deploying
    data = out(run("vm", "list"))
    assert "anything-new" in {v["name"] for v in data["vms"]}


# ---- config / token ------------------------------------------------------------


def test_configure_set_token_from_stdin(fake, run, tmp_path):
    r = run("configure", "set", "token", "-", input="JWT newtok\n")
    assert r.exit_code == 0
    assert 'token = "newtok"' in (tmp_path / "credentials.toml").read_text()
    assert (tmp_path / "credentials.toml").stat().st_mode & 0o777 == 0o600


def test_configure_set_token_rejects_argument(fake, run):
    assert run("configure", "set", "token", "secret").exit_code == 2


def test_configure_list_masks_token(fake, run):
    r = run("configure", "list")
    assert "tok" not in out(r)["token"] or out(r)["token"] == "****"
    assert out(r)["project"] == PROJECT


def test_api_get(fake, run):
    r = run("api", "get", "/api/project/assigned/")
    assert out(r)[0]["projects"][0]["uuid"] == PROJECT


def test_configure_shows_api_enablement_help_and_saves(fake, run, interactive, tmp_path):
    r = run("configure", input="tok\nshindo\nshindo-\n\nn\n")
    assert r.exit_code == 0, r.output
    assert "mdx-help@mdx.jp" in r.stderr
    assert "enable API access" in r.stderr
    # every framed line fits the box
    assert len({len(l) for l in r.stderr.splitlines() if l[:1] in "┌│└" and l}) == 1
    assert 'token = "tok"' in (tmp_path / "credentials.toml").read_text()
    assert f'project = "{PROJECT}"' in (tmp_path / "config.toml").read_text()


# ---- behavior seen on the real API ----------------------------------------------


def test_project_list_flattens_organizations(fake, run):
    rows = out(run("project", "list"))
    assert [(p["id"], p["organization"], p["default"]) for p in rows] == [(PROJECT, "Org", True)]


def test_list_follows_pages(fake, run):
    fake.max_page = 4
    assert out(run("vm", "list", "--all"))["summary"]["project_total"] == 6


def test_deallocated_counts_as_stopped(fake, run, interactive):
    fake.vms[vm_uuid(2)]["status"] = "Deallocated"
    assert out(run("vm", "shutdown", "shindo-old", "--yes"))["changed"] is False
    assert fake.mutations() == []
    assert run("vm", "destroy", "shindo-old", input="shindo-old\n").exit_code == 0
    assert vm_uuid(2) not in fake.vms


def test_destroy_refused_while_task_running(fake, run, interactive):
    fake.task_status = "Running"
    for ref in ("shindo-old", vm_uuid(2)):
        assert run("vm", "destroy", ref, input="shindo-old\n").exit_code == 10
    assert fake.mutations() == []


def test_auto_refresh_when_two_hours_or_less_are_left(fake, run, monkeypatch, tmp_path):
    import time

    refresh = ("POST", "/api/refresh/")
    for minutes, expected in ((121, 0), (119, 1)):
        tok = _jwt(int(time.time()) + minutes * 60)
        fake.valid_tokens = {tok, "tok"}
        run("configure", "set", "token", "-", input=tok)
        fake.calls.clear()
        assert run("vm", "list").exit_code == 0
        assert fake.calls.count(refresh) == expected
    assert 'token = "tok"' in (tmp_path / "credentials.toml").read_text()  # the new token was saved


def test_auto_refresh_can_be_turned_off(fake, run):
    import time

    tok = _jwt(int(time.time()) + 600)
    fake.valid_tokens = {tok}
    run("configure", "set", "token", "-", input=tok)
    run("configure", "set", "auto_refresh", "false")
    assert run("vm", "list").exit_code == 0
    assert ("POST", "/api/refresh/") not in fake.calls


# ---- output format ----------------------------------------------------------------


def test_text_is_default_even_with_old_output_setting(fake, run, tmp_path):
    with open(tmp_path / "config.toml", "a") as fh:
        fh.write('output = "json"\n')
    r = run("vm", "list", json=False)
    assert r.stdout.splitlines()[:2] == ["  ●  shindo-gpu01  Running", "  ◐  shindo-old    Stopped"]
    assert "2 of 6 running" in r.stdout


def test_format_flags_work_before_and_after_the_command(fake, run):
    after = run("vm", "list", "--json", json=False)
    assert out(after) == out(run("--json", "vm", "list", json=False))
    assert run("vm", "list", "--table", json=False).stdout.startswith("ID ")
    assert run("configure", "list", "--table", json=False).stdout.startswith("FIELD ")


def test_json_and_table_conflict(fake, run):
    assert run("vm", "list", "--json", "--table", json=False).exit_code == 2
    assert run("--json", "vm", "list", "--table", json=False).exit_code == 2


def test_every_command_accepts_format_flags():
    import click

    from mdxcli.cli import cli

    def leaves(cmd):
        if isinstance(cmd, click.Group):
            for sub in cmd.commands.values():
                yield from leaves(sub)
        else:
            yield cmd

    for cmd in leaves(cli):
        assert {"json", "table"} <= {p.name for p in cmd.params}, cmd.name


# ---- token times -------------------------------------------------------------------


def _jwt(exp):
    import base64

    body = base64.urlsafe_b64encode(json.dumps({"orig_iat": exp - 10800, "exp": exp}).encode()).decode().rstrip("=")
    return f"h.{body}.s"


def test_auth_status_shows_expiry_and_reads_old_key(fake, run, tmp_path):
    import time

    tok = _jwt(int(time.time()) + 9000 + 30)
    fake.valid_tokens = {tok}
    cred = tmp_path / "credentials.toml"
    cred.write_text(f'[default]\ntoken = "{tok}"\nrefreshed_at = "2026-12-08T13:22:50+09:00"\n')
    cred.chmod(0o600)
    data = out(run("auth", "status"))
    assert data["token_saved_at"] == "2026-12-08T13:22:50+09:00"
    assert data["token_remaining"] == "2h 30m"
    assert "2h 30m left" in run("auth", "status", json=False).stdout


def test_auth_status_expired(fake, run, tmp_path, monkeypatch):
    monkeypatch.setenv("MDX_TOKEN", _jwt(1000000))
    fake.valid_tokens = set()
    r = run("auth", "status")
    assert r.exit_code == 3
    assert out(r)["token_remaining"] == "expired"
    assert "--token-only" in run("auth", "status", json=False).stderr


# ---- human output -------------------------------------------------------------------


def test_human_output_of_every_kind_of_command(fake, run, interactive, tmp_path):
    def text(*args, **kw):
        r = run(*args, json=False, **kw)
        assert r.exit_code == 0, r.output
        return r.stdout

    assert "Running" in text("vm", "describe", "shindo-gpu01")
    assert "Start  tanaka@lab.example" in text("vm", "history", "shindo-gpu01")
    assert "Lab  (default)" in text("project", "list")
    assert text("configure", "get", "user") == "shindo\n"
    assert "Token" in text("configure", "list")
    assert "No operations" in text("audit", "list")
    assert "Token refreshed" in text("auth", "refresh")
    assert "Dry run" in text("vm", "shutdown", "shindo-gpu01", "--dry-run")
    assert "Shutdown finished" in text("vm", "shutdown", "shindo-gpu01", "--yes", "--wait")
    assert "already stopped" in text("vm", "stop", "shindo-gpu01", "--yes")
    assert "Start requested" in text("vm", "start", "shindo-gpu01", "--yes")
    assert "Deletion requested" in text("vm", "destroy", "shindo-old", input="shindo-old\n")
    assert "registered as yours" in text("vm", "adopt", "tanaka-off", input="y\n")
    assert "no longer" in text("vm", "disown", "tanaka-off")
    spec = tmp_path / "s.yaml"
    spec.write_text("vm_name: shindo-new\n")
    assert "vm_name: shindo-new" in text("vm", "create", "--spec", str(spec), "--dry-run")
    assert "Creation requested" in text("vm", "create", "--spec", str(spec), "--yes")
    assert "shindo-new" in text("audit", "list")


def test_human_list_shows_id_only_for_duplicate_names(fake, run):
    text = run("vm", "list", "--all", json=False).stdout
    assert vm_uuid(5) in text and vm_uuid(6) in text
    assert vm_uuid(3) not in text


def test_human_list_without_own_vms_explains_next_step(fake, run):
    run("configure", "set", "owner_prefix", "nobody-")
    assert "mdx vm adopt" in run("vm", "list", json=False).stdout


def test_human_list_names_the_running_task(fake, run):
    history = ("GET", f"/api/history/project/{PROJECT}/")
    run("vm", "list", json=False)
    assert history not in fake.calls  # nothing is busy: no extra request
    fake.vms[vm_uuid(2)]["running_tasks"] = [{"uuid": "task-1", "progress": 50}]
    fake.vms[vm_uuid(1)]["running_tasks"] = [{"uuid": "not-in-history", "progress": 50}]
    lines = run("vm", "list", json=False).stdout.splitlines()
    assert lines[0].endswith("busy")
    assert lines[1].endswith("busy: OVF Export")
    assert fake.calls.count(history) == 1


# ---- token refresh report ------------------------------------------------------------


def _main(monkeypatch, capsys, *args):
    """Run the real entry point. Returns (exit code, stdout, stderr)."""
    from mdxcli import cli

    monkeypatch.setattr("sys.argv", ["mdx", *args])
    code = 0
    try:
        cli.main()
    except SystemExit as err:
        code = err.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _save_token(fake, run, minutes):
    import time

    tok = _jwt(int(time.time()) + minutes * 60 + 30)
    fake.valid_tokens = {tok, "tok"}
    run("configure", "set", "token", "-", input=tok)


@pytest.mark.parametrize("flags", [(), ("--json",)])
def test_nothing_is_reported_unless_the_refresh_failed(fake, run, monkeypatch, capsys, flags):
    refresh = ("POST", "/api/refresh/")
    _save_token(fake, run, 150)  # not needed
    code, _, stderr = _main(monkeypatch, capsys, "vm", "list", *flags)
    assert code == 0 and stderr == "" and refresh not in fake.calls
    _save_token(fake, run, 60)  # refreshed
    assert _main(monkeypatch, capsys, "vm", "list", *flags)[2] == ""
    assert fake.calls.count(refresh) == 1
    run("configure", "set", "auto_refresh", "false")  # off
    assert _main(monkeypatch, capsys, "vm", "list", *flags)[2] == ""


def test_error_json_has_no_token_refresh_unless_it_failed(fake, run, monkeypatch, capsys):
    _save_token(fake, run, 150)
    code, _, stderr = _main(monkeypatch, capsys, "vm", "describe", "nope", "--json")
    assert code == 4 and list(json.loads(stderr)) == ["error"]


def test_failed_refresh_is_reported_but_command_succeeds(fake, run, monkeypatch, capsys):
    _save_token(fake, run, 60)
    fake.refresh_ok = False
    code, stdout, stderr = _main(monkeypatch, capsys, "vm", "list")
    assert code == 0 and "shindo-gpu01" in stdout
    assert "✘ Token refresh: failed (1h 0m left)" in stderr
    assert fake.calls.count(("POST", "/api/refresh/")) == 1


def test_report_in_json_mode_keeps_both_streams_parseable(fake, run, monkeypatch, capsys):
    _save_token(fake, run, 60)
    fake.refresh_ok = False
    code, stdout, stderr = _main(monkeypatch, capsys, "vm", "list", "--json")
    assert code == 0 and json.loads(stdout)["summary"]
    assert json.loads(stderr)["token_refresh"]["status"] == "failed"
    code, stdout, stderr = _main(monkeypatch, capsys, "vm", "describe", "nope", "--json")
    assert code == 4 and stdout == ""
    assert json.loads(stderr)["error"]["code"] == "NOT_FOUND"
    assert json.loads(stderr)["token_refresh"]["status"] == "failed"
    fake.valid_tokens = set()
    code, stdout, stderr = _main(monkeypatch, capsys, "auth", "status", "--json")
    assert code == 3 and json.loads(stdout)["valid"] is False
    assert json.loads(stderr)["token_refresh"]["status"] == "failed"


def test_no_report_when_api_is_not_used(fake, monkeypatch, capsys):
    assert _main(monkeypatch, capsys, "configure", "list")[2] == ""


def test_create_wait_reports_failed_creation(fake, run, tmp_path):
    fake.deploy_fails = True
    spec = tmp_path / "s.yaml"
    spec.write_text("vm_name: shindo-new\n")
    assert run("vm", "create", "--spec", str(spec), "--yes", "--wait").exit_code == 5


def test_describe_while_ip_is_being_assigned(fake, run):
    fake.vms[vm_uuid(1)]["service_networks"] = [{"ipv4_address": ["IPアドレスが割り当たるまで5分程度かかります。"]}]
    assert "being assigned" in run("vm", "describe", "shindo-gpu01", json=False).stdout
    fake.vms[vm_uuid(1)]["service_networks"] = [{"ipv4_address": ["10.0.0.1"]}]
    assert "10.0.0.1" in run("vm", "describe", "shindo-gpu01", json=False).stdout


# ---- users and points ---------------------------------------------------------------


def test_project_users(fake, run):
    users = out(run("project", "users"))
    assert [(u["email"], u["admin"]) for u in users] == [("tanaka@lab.example", True), ("shindo@lab.example", False)]
    assert "2 users" in run("project", "users", json=False).stdout


def test_history_and_describe_show_emails(fake, run):
    entry = out(run("vm", "history", "tanaka-exp"))[0]
    assert (entry["user_name"], entry["user_email"]) == ("someone@example.ac.jp", "tanaka@lab.example")
    d = out(run("vm", "describe", "tanaka-exp"))
    assert d["created_by"] is None and d["last_operation"]["email"] == "tanaka@lab.example"
    assert "Start by tanaka@lab.example" in run("vm", "describe", "tanaka-exp", json=False).stdout


def test_ids_are_shown_when_the_user_list_is_unavailable(fake, run):
    fake.users_ok = False
    r = run("vm", "history", "tanaka-exp", json=False)
    assert r.exit_code == 0 and "someone@example.ac.jp" in r.stdout
    assert "Start by someone@example.ac.jp" in run("vm", "describe", "tanaka-exp", json=False).stdout


def test_warning_for_other_peoples_vm_names_the_last_operator(fake, run, interactive):
    r = run("vm", "shutdown", "tanaka-exp", "--i-know-this-is-not-mine", input="no\n")
    assert "Start  by tanaka@lab.example" in r.stderr
    assert fake.mutations() == []


def test_project_points_counts_only_usable_ones(fake, run):
    d = out(run("project", "points"))
    assert (d["remaining"], d["purchased"], [p["id"] for p in d["points"]]) == (749.5, 1000, ["live"])
    fake.max_page = 2  # every page is read
    d = out(run("project", "points", "--all"))
    assert d["remaining"] == 749.5 and len(d["points"]) == 3
    assert "749.50 of 1,000 points" in run("project", "points", json=False).stdout
    fake.points = fake.points[1:]
    assert "No usable points left" in run("project", "points", json=False).stdout


def test_project_points_estimates_the_time_left(fake, run):
    d = out(run("project", "points"))
    # 2 GPU packs running, 20 CPU packs running + 10 reserved, 800 GB of disk
    assert [d["rate"][k]["per_hour"] for k in ("gpu", "cpu", "disk")] == [100, 3, 1]
    assert d["rate"]["per_hour"] == 104 and d["expires_unused"] is False
    assert d["runs_out_at"] == "2026-12-08 22:12"  # 749.5 / 104 hours after the last update
    assert "104.00 points/hour" in run("project", "points", json=False).stdout


@pytest.mark.parametrize("resources", [None, {"type": "専有", "disk_size": {"used": 1, "unused": 0}}])
def test_project_points_without_an_estimate(fake, run, resources):
    fake.resources = resources
    r = run("project", "points")
    assert r.exit_code == 0 and out(r)["remaining"] == 749.5 and out(r)["rate"] is None
    text = run("project", "points", json=False)
    assert text.exit_code == 0 and "Time left" not in text.stdout


def test_points_that_expire_first_are_used_first():
    from mdxcli import points

    start = points.parse("2026-12-01 00:00")
    early = {"remaining": 1000, "expires_at": "2026-12-02 00:00:00"}
    late = {"remaining": 100, "expires_at": "2027-03-31 23:59:59"}
    # 10/hour: 240 used and 760 lost by 12-02, then 10 more hours
    assert points.runs_out([late, early], 10, start) == (points.parse("2026-12-02 10:00"), True)
    assert points.runs_out([late], 0, start) == (points.parse("2027-03-31 23:59:59"), True)


# ---- vm create (questions) -----------------------------------------------------------


@pytest.fixture
def ssh_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True, exist_ok=True)
    (home / ".ssh" / "id_ed25519.pub").write_text("ssh-ed25519 AAAA me@host\n")
    (home / ".ssh" / "id_ed25519").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    monkeypatch.setenv("HOME", str(home))
    return home


def test_create_asks_and_defaults_are_enough(fake, run, interactive, ssh_home):
    # name, then Enter for: OS, type, cores, disk, key, start; no SSH; y to confirm
    r = run("vm", "create", input="test\n\n\n\n\n\n\nn\ny\n", json=False)
    assert r.exit_code == 0, r.output
    assert fake.deployed == {
        "vm_name": "shindo-test", "project": PROJECT, "catalog": "c-24", "template_name": "t-24", "os_type": "Linux",
        "pack_type": "cpu", "pack_num": 4, "disk_size": 40, "storage_network": "portgroup", "service_level": "spot",
        "network_adapters": [{"adapter_number": 1, "segment": "seg-1"}], "shared_key": "ssh-ed25519 AAAA me@host",
        "power_on": True, "nvlink": False}
    assert "0.4 points/hour" in r.stderr and "mdx vm login shindo-test" in r.stdout
    assert "Creation finished" in r.stdout  # waits by default


def test_create_asks_again_after_a_wrong_answer(fake, run, interactive, ssh_home):
    # taken name, several VMs at once, ok / OS 1 / GPU / 9 is too many, 2 / disk over the 100 GB left, 100 /
    # another key file: the private key is refused, then the public one / don't start / confirm
    r = run("vm", "create", input="gpu01\nx-[1-3]\ntrain\n1\n2\n9\n2\n101\n100\n2\n~/.ssh/id_ed25519\n~/.ssh/id_ed25519.pub\nn\ny\n")
    assert r.exit_code == 0, r.output
    d = fake.deployed
    assert (d["vm_name"], d["catalog"], d["pack_type"], d["pack_num"], d["disk_size"], d["power_on"]) == ("shindo-train", "c-22", "gpu", 2, 100, False)
    assert d["shared_key"].startswith("ssh-ed25519")
    assert "already exists" in r.stderr and "PRIVATE key" in r.stderr


def test_create_changes_nothing_when_declined_or_dry_run(fake, run, interactive, ssh_home):
    assert run("vm", "create", input="test\n\n\n\n\n\n\ny\nn\n").exit_code == 0
    assert run("vm", "create", "--name", "test", "--dry-run", input="\n\n\n\n\n\n").exit_code == 0
    assert fake.mutations() == []


def test_create_needs_a_spec_without_a_terminal(fake, run):
    r = run("vm", "create", "--yes")
    assert r.exit_code == 2 and "--spec" in r.exception.message
    assert fake.mutations() == []


def test_deploy_still_works_but_is_hidden(fake, run, tmp_path):
    spec = tmp_path / "spec.yaml"
    spec.write_text("vm_name: shindo-new\n")
    assert run("vm", "deploy", "--spec", str(spec), "--yes").exit_code == 0
    assert "deploy" not in run("vm", "--help", json=False).stdout


# ---- ssh ------------------------------------------------------------------------------

import subprocess  # noqa: E402
import time  # noqa: E402

from mdxcli import ssh  # noqa: E402

OWN_CONFIG = "# mine\nHost *\n    ServerAliveInterval 30\n\nHost web\n    HostName 192.0.2.7\n"


@pytest.fixture
def ssh_calls(monkeypatch, interactive, ssh_home):
    """A human whose ssh is recorded instead of run. Hosts in `up` answer."""
    calls = []
    calls_up = {"198.51.100.1"}
    monkeypatch.setattr(ssh, "reachable", lambda host, port=22, timeout=5: host in calls_up)
    monkeypatch.setattr(cli_mod.subprocess, "call", lambda args: calls.append(args) or 0)
    return calls, calls_up


def _state():
    return ssh.load()[vm_uuid(1)]


def test_login_sets_up_dnat_and_acl_for_my_ip_only(fake, run, ssh_calls):
    calls, _ = ssh_calls
    r = run("vm", "login", "shindo-gpu01", input="\n\n")  # user, key
    assert r.exit_code == 0, r.output
    assert (fake.dnats[-1]["pool_address"], fake.dnats[-1]["dst_address"]) == ("198.51.100.1", "10.0.0.1")
    rule = fake.acls[-1]
    assert (rule["src_address"], rule["src_mask"], rule["dst_address"], rule["dst_mask"], rule["dst_port"]) == ("203.0.113.5", "32", "10.0.0.1", "32", "22")
    assert len(calls) == 1 and "HostName=198.51.100.1" in calls[0] and "User=mdx-user01" in calls[0]
    assert [e["command"] for e in audit.read()] == ["dnat create", "acl create"]
    before = len(fake.mutations())
    assert run("vm", "login", "shindo-gpu01").exit_code == 0  # the second time: straight to ssh
    assert len(calls) == 2 and len(fake.mutations()) == before


def test_login_starts_a_stopped_vm_without_asking(fake, run, ssh_calls):
    fake.vms[vm_uuid(1)]["status"] = "Deallocated"
    r = run("vm", "login", "shindo-gpu01", input="\n\n")
    assert r.exit_code == 0, r.output
    assert "Continue?" not in r.stderr and "Open SSH to the internet" in r.stderr  # but says what it does
    assert fake.vms[vm_uuid(1)]["status"] == "PowerON" and len(ssh_calls[0]) == 1


def test_login_never_changes_other_peoples_vms(fake, run, ssh_calls):
    assert run("vm", "login", "tanaka-exp").exit_code == 10
    assert fake.mutations() == []


def test_ssh_configure_declined_changes_nothing(fake, run, ssh_calls):
    assert run("vm", "ssh-configure", "shindo-gpu01", input="\n\nn\n").exit_code == 1
    assert fake.mutations() == [] and ssh_calls[0] == [] and ssh.load() == {}


def test_ssh_setup_is_refused_for_other_peoples_vms_and_without_a_human(fake, run, ssh_home):
    assert run("vm", "ssh-configure", "tanaka-exp").exit_code == 10
    assert run("vm", "ssh-configure", "shindo-gpu01").exit_code == 11
    assert run("vm", "login", "shindo-gpu01").exit_code == 11
    r = run("vm", "ssh-configure", "shindo-gpu01", "--dry-run")
    assert r.exit_code == 0 and out(r)["open_to"] == "203.0.113.5/32"
    assert fake.mutations() == [] and ssh.load() == {}


def test_no_acl_rule_when_ssh_is_already_open_to_anyone(fake, run, ssh_calls):
    fake.acls[0].update(dst_address="10.0.0.0", dst_mask="24", dst_port="8000,20-25")
    r = run("vm", "login", "shindo-gpu01", input="\n\n")
    assert r.exit_code == 0, r.output
    assert len(fake.acls) == 1 and "ANYONE" in r.stderr


def test_my_ip_changed_replaces_only_my_rule(fake, run, ssh_calls, monkeypatch):
    run("vm", "login", "shindo-gpu01", input="\n\n")
    monkeypatch.setattr(ssh, "my_ip", lambda: "203.0.113.77")
    ssh_calls[1].clear()  # no answer from the new place ...
    real = ssh.apply
    monkeypatch.setattr(ssh, "apply", lambda *a: (real(*a), ssh_calls[1].add("198.51.100.1")))  # ... until the rule is there
    r = run("vm", "login", "shindo-gpu01")
    assert r.exit_code == 0, r.output
    assert [a["src_address"] for a in fake.acls] == ["0.0.0.0", "203.0.113.77"]
    assert [a["uuid"] for a in _state()["acls"]] == [fake.acls[-1]["uuid"]]


def test_vm_got_another_private_ip(fake, run, ssh_calls):
    run("vm", "login", "shindo-gpu01", input="\n\n")
    fake.vms[vm_uuid(1)]["service_networks"][0]["ipv4_address"] = ["10.0.0.50"]
    r = run("vm", "ssh-configure", "shindo-gpu01", input="y\nn\n")
    assert r.exit_code == 0, r.output
    assert len(fake.dnats) == 2 and fake.dnats[-1]["dst_address"] == "10.0.0.50"
    assert [a["dst_address"] for a in fake.acls] == ["10.0.0.3", "10.0.0.50"]


def test_no_free_global_ip(fake, run, ssh_calls):
    fake.free_ips = []
    r = run("vm", "login", "shindo-gpu01", input="\n\n")
    assert r.exit_code == 2 and "No free global IP" in r.exception.message
    assert fake.mutations() == []


def test_failed_network_change_is_reported_and_can_be_cleaned_up(fake, run, ssh_calls):
    fake.net_status = "Failed"
    r = run("vm", "login", "shindo-gpu01", input="\n\n")
    assert r.exit_code == 5 and "boom" in r.exception.message and ssh_calls[0] == []
    assert _state()["dnat"]["pool_address"] == "198.51.100.1"


def test_remove_and_destroy_return_at_once_and_touch_only_what_mdx_made(fake, run, ssh_calls):
    others = (fake.dnats[:], fake.acls[:])
    run("vm", "login", "shindo-gpu01", input="\n\n")
    fake.net_status = "Running"  # never finishes: waiting for it would hang
    assert run("vm", "ssh-configure", "shindo-gpu01", "--remove", input="y\n").exit_code == 0
    assert (fake.dnats, fake.acls) == others and ssh.load() == {}

    fake.net_status, fake.free_ips = "Completed", ["198.51.100.1"]
    run("vm", "login", "shindo-gpu01", input="\n\n")
    fake.net_status = "Running"
    run("vm", "stop", "shindo-gpu01", "--yes")
    assert run("vm", "destroy", "shindo-gpu01", input="shindo-gpu01\n").exit_code == 0
    assert (fake.dnats, fake.acls) == others and ssh.load() == {}


def test_dnat_that_now_points_elsewhere_is_left_alone(fake, run, ssh_calls):
    run("vm", "login", "shindo-gpu01", input="\n\n")
    fake.dnats[-1]["dst_address"] = "10.0.0.4"  # reused by someone on the portal
    run("vm", "ssh-configure", "shindo-gpu01", "--remove", input="y\n")
    assert fake.dnats[-1]["dst_address"] == "10.0.0.4"


def test_login_uses_a_hand_written_host(fake, run, ssh_calls, ssh_home):
    (ssh_home / ".ssh" / "config").write_text("Host shindo-gpu01\n    HostName 198.51.100.1\n")
    assert run("vm", "login", "shindo-gpu01").exit_code == 0
    assert ssh_calls[0][0][-1] == "shindo-gpu01" and fake.mutations() == []


def test_include_keeps_the_users_ssh_config_working(fake, run, ssh_calls, ssh_home):
    conf = ssh_home / ".ssh" / "config"
    conf.write_text(OWN_CONFIG)
    conf.chmod(0o600)
    r = run("vm", "ssh-configure", "shindo-gpu01", input="\n\ny\ny\n")  # user, key, continue, add the line
    assert r.exit_code == 0, r.output
    assert out(r)["command"] == "ssh shindo-gpu01"
    assert conf.read_text().endswith(OWN_CONFIG) and conf.stat().st_mode & 0o777 == 0o600
    assert (ssh_home / ".ssh" / "config.before-mdxcli").read_text() == OWN_CONFIG

    def real_ssh(host):
        text = subprocess.run(["ssh", "-G", "-F", str(conf), host], capture_output=True, text=True, check=True).stdout
        return dict(line.split(" ", 1) for line in text.splitlines() if " " in line)

    ours, web = real_ssh("shindo-gpu01"), real_ssh("web")
    assert (ours["hostname"], ours["user"], ours["hostkeyalias"]) == ("198.51.100.1", "mdx-user01", f"mdx-{vm_uuid(1)}")
    assert (web["hostname"], web["serveraliveinterval"]) == ("192.0.2.7", "30") and "hostkeyalias" not in web
    size = conf.stat().st_size
    run("vm", "ssh-configure", "shindo-gpu01")
    assert conf.stat().st_size == size  # added only once


def test_configure_asks_before_adding_the_include(fake, run, interactive, tmp_path):
    conf = tmp_path / "home" / ".ssh" / "config"
    run("configure", input="tok\nshindo\nshindo-\n\nn\n")
    assert not conf.exists()
    assert run("configure", input="tok\nshindo\nshindo-\n\ny\n").exit_code == 0
    assert ssh.has_include(conf) and 'ssh_config = "~/.ssh/config"' in (tmp_path / "config.toml").read_text()


def test_include_inside_a_host_block_does_not_count(fake, tmp_path):
    conf = tmp_path / "c"
    conf.write_text(f"Host web\n    {ssh.include_line()}\n")
    assert not ssh.has_include(conf)
    conf.write_text(f"{ssh.include_line()}\nHost web\n")
    assert ssh.has_include(conf)


def test_dnat_and_acl_are_sent_before_waiting(fake, run, ssh_calls):
    run("vm", "login", "shindo-gpu01", input="\n\n")
    sent = [i for i, c in enumerate(fake.calls) if c[0] == "POST"]
    polls = [i for i, c in enumerate(fake.calls) if c[1] == f"/api/history/project/{PROJECT}/"]
    assert len(sent) == 2 and not any(sent[0] < i < sent[1] for i in polls)


def test_second_login_after_a_stop_does_not_wait_for_the_ip(fake, run, ssh_calls, monkeypatch):
    calls, up = ssh_calls
    run("vm", "login", "shindo-gpu01", input="\n\n")
    v = fake.vms[vm_uuid(1)]
    v["status"], v["service_networks"][0]["ipv4_address"] = "Deallocated", ["takes about 5 minutes"]
    monkeypatch.setattr(ssh, "reachable", lambda host, port=22, timeout=5: v["status"] == "PowerON")
    before = len(fake.dnats)
    assert run("vm", "login", "shindo-gpu01").exit_code == 0
    assert len(calls) == 2 and len(fake.dnats) == before


# ---- alias ----------------------------------------------------------------------------


def test_alias_works_wherever_a_vm_name_does(fake, run, ssh_calls):
    assert run("vm", "alias", "shindo-gpu01", "train").exit_code == 0
    assert out(run("vm", "describe", "train"))["id"] == vm_uuid(1)
    assert out(run("vm", "alias")) == [{"alias": "train", "name": "shindo-gpu01", "id": vm_uuid(1)}]
    assert "shindo-gpu01  train  Running" in run("vm", "list", json=False).stdout
    assert run("vm", "login", "train", input="\n\n").exit_code == 0
    assert "Host train shindo-gpu01\n" in ssh.ssh_config_path().read_text()
    run("vm", "alias", "train", "big")  # one alias per VM
    assert run("vm", "describe", "train").exit_code == 4
    assert "Host big shindo-gpu01\n" in ssh.ssh_config_path().read_text()
    run("vm", "alias", "big", "--remove")
    assert run("vm", "describe", "big").exit_code == 4
    assert "Host shindo-gpu01\n" in ssh.ssh_config_path().read_text()


def test_alias_can_not_hide_another_vm_or_host(fake, run, ssh_home):
    (ssh_home / ".ssh" / "config").write_text(OWN_CONFIG)
    for bad in ("tanaka-exp", "web", "a b", "*", vm_uuid(3)):
        assert run("vm", "alias", "shindo-gpu01", bad).exit_code == 2, bad
    assert run("vm", "alias", "tanaka-exp", "mine").exit_code == 10
    assert run("vm", "alias", "shindo-gpu01", "x").exit_code == 0
    assert run("vm", "alias", "shindo-old", "x").exit_code == 2
    fake.vms[vm_uuid(3)]["name"] = "x"  # someone creates a VM with that name later
    assert run("vm", "shutdown", "x", "--yes").exit_code == 2
    assert fake.mutations() == []


def test_destroy_by_alias_still_needs_the_real_name(fake, run, interactive):
    run("vm", "alias", "shindo-old", "old")
    run("vm", "destroy", "old", input="old\n")
    assert vm_uuid(2) in fake.vms
    assert run("vm", "destroy", "old", input="shindo-old\n").exit_code == 0
    assert vm_uuid(2) not in fake.vms and out(run("vm", "alias")) == []


# ---- spinner --------------------------------------------------------------------------


def test_spinner_moves_on_a_terminal_and_is_silent_elsewhere(monkeypatch, capsys):
    import io
    import time

    from mdxcli import ui

    with ui.Spinner("Working", keep=True) as sp:
        sp.note("20%")
    assert capsys.readouterr().err == ""

    class Tty(io.StringIO):
        encoding = "utf-8"

        def isatty(self):
            return True

    tty = Tty()
    monkeypatch.setattr("sys.stderr", tty)
    with ui.Spinner("Working", keep=True) as sp:
        sp.note("20%")
        time.sleep(0.35)
    text = tty.getvalue()
    assert "⠋" in text and "⠙" in text and "20%" in text and "✔" in text.splitlines()[-1]


def _real_ssh(command, home):
    """What the real ssh makes of a command that mdx printed."""
    args = [a.replace("~", str(home), 1) if a.startswith("~/") else a for a in command.split()]
    text = subprocess.run([args[0], "-G", *args[1:]], capture_output=True, text=True, check=True).stdout
    return dict(line.split(" ", 1) for line in text.splitlines() if " " in line)


def test_login_and_alias_show_an_ssh_command_that_works(fake, run, ssh_calls, ssh_home):
    r = run("vm", "login", "shindo-gpu01", input="\n\n")
    shown = [line.split("Same as:")[1].strip() for line in r.stderr.splitlines() if "Same as:" in line]
    assert len(shown) == 1 and shown[0].startswith("ssh -F ")  # no Include yet
    assert _real_ssh(shown[0], ssh_home)["hostname"] == "198.51.100.1"

    # alias given after the login
    command = out(run("vm", "alias", "shindo-gpu01", "train"))["ssh_command"]
    assert command.endswith(" train") and _real_ssh(command, ssh_home)["hostname"] == "198.51.100.1"
    assert command in run("vm", "login", "train").stderr

    conf = ssh_home / ".ssh" / "config"
    conf.write_text(OWN_CONFIG)
    ssh.add_include(conf)
    assert "Same as:  ssh train\n" in run("vm", "login", "train").stderr
    for name in ("train", "shindo-gpu01"):
        assert _real_ssh(f"ssh -F {conf} {name}", ssh_home)["hostname"] == "198.51.100.1"


def test_alias_given_before_the_first_login(fake, run, ssh_calls, ssh_home):
    assert out(run("vm", "alias", "shindo-gpu01", "train"))["ssh_command"] is None
    run("vm", "login", "train", input="\n\n")
    assert _real_ssh(f"ssh -F {ssh.ssh_config_path()} train", ssh_home)["hostname"] == "198.51.100.1"


# ---- deallocate -----------------------------------------------------------------------


def test_list_tells_stopped_from_deallocated(fake, run):
    fake.vms[vm_uuid(4)]["status"] = "Deallocated"
    text = run("vm", "list", "--all", json=False).stdout
    assert "◐  shindo-old    Stopped" in text and "○  tanaka-off    Deallocated" in text
    assert "2 of 6 running  (3 stopped, 1 deallocated)" in text
    assert text.index("shindo-old") < text.index("tanaka-off")


def test_deallocate_a_stopped_vm(fake, run):
    hint = run("vm", "shutdown", "shindo-gpu01", "--yes", "--wait", json=False).stdout
    assert "mdx vm deallocate shindo-gpu01" in hint
    r = run("vm", "deallocate", "shindo-gpu01", "--yes", "--wait")
    assert out(r)["status_after"] == "Deallocated"
    assert out(run("vm", "deallocate", "shindo-gpu01", "--yes"))["changed"] is False


def test_deallocate_a_running_vm_needs_a_human_if_it_would_be_forced_off(fake, run):
    tools = fake.vms[vm_uuid(1)]["vmware_tools"] = {"status": "実行されていません"}
    assert run("vm", "deallocate", "shindo-gpu01", "--yes").exit_code == 11
    assert fake.mutations() == []
    tools["status"] = "最新バージョンが実行されています"
    assert run("vm", "deallocate", "shindo-gpu01", "--yes").exit_code == 0
    assert run("vm", "deallocate", "tanaka-exp", "--yes").exit_code == 10


def test_up_and_down_are_start_and_deallocate(fake, run):
    r = run("vm", "up", "shindo-old", "--yes", "--wait")
    assert (out(r)["action"], out(r)["status_after"]) == ("start", "PowerON")
    fake.vms[vm_uuid(2)]["vmware_tools"] = {"status": "最新バージョンが実行されています"}
    assert run("vm", "down", "shindo-old").exit_code == 11  # confirms like the original
    r = run("vm", "down", "shindo-old", "--yes", "--wait")
    assert (out(r)["action"], out(r)["status_after"]) == ("deallocate", "Deallocated")
    assert run("vm", "down", "tanaka-exp", "--yes").exit_code == 10


def test_waiting_for_the_private_ip_tells_whether_the_os_is_up(fake):
    from mdxcli import config
    from mdxcli.client import MdxClient

    v = fake.vms[vm_uuid(1)]
    net, v["vmware_tools"] = v["service_networks"][0], {"status": "実行されていません"}
    net["ipv4_address"] = ["takes about 5 minutes"]
    notes = []

    class Sp:
        def note(self, text):  # the VM gets one step further after every look
            notes.append(text)
            if len(notes) == 1:
                v["vmware_tools"]["status"] = "最新バージョンが実行されています"
            else:
                net["ipv4_address"] = ["10.0.0.1"]

    before = len(fake.calls)
    assert ssh.wait_private_ip(MdxClient(config.load_settings()), vm_uuid(1), Sp()) == ("10.0.0.1", "Lab network")
    assert notes == ["OS is booting", "OS is up"]
    assert len(fake.calls) - before == 3  # one request per look


# ---- init -----------------------------------------------------------------------------

from mdxcli import initvm  # noqa: E402
from mdxcli.errors import ApiError, MdxError  # noqa: E402


@pytest.fixture
def init_runs(monkeypatch, ssh_calls):
    runs = []
    monkeypatch.setattr(initvm, "run", lambda command, script, name: runs.append((command, script, name)))
    return runs


def test_init_writes_a_template_and_does_not_run_it_unasked(fake, run, init_runs):
    run("vm", "ssh-configure", "shindo-gpu01", input="\n\ny\nn\n")
    before = fake.mutations()
    r = run("vm", "init", "shindo-gpu01", input="\n")
    assert r.exit_code == 0 and out(r)["changed"] is False
    assert initvm.default_path().read_text() == initvm.TEMPLATE
    assert init_runs == [] and fake.mutations() == before


def test_init_recommends_ssh_configure_instead_of_changing_anything(fake, run, init_runs, ssh_calls):
    initvm.write_template()
    for name in ("shindo-gpu01", "shindo-old"):  # running without DNAT, and stopped
        r = run("vm", "init", name)
        assert r.exit_code == 1 and f"mdx vm ssh-configure {name}" in r.exception.message
    assert fake.mutations() == []
    run("vm", "ssh-configure", "shindo-gpu01", input="\n\ny\nn\n")
    before = fake.mutations()
    ssh_calls[1].clear()  # set up, but doesn't answer any more
    assert "ssh-configure" in run("vm", "init", "shindo-gpu01").exception.message
    assert init_runs == [] and fake.mutations() == before


def test_init_runs_the_script_once_ssh_works(fake, run, init_runs, tmp_path):
    script = tmp_path / "gpu.sh"
    script.write_bytes(b"echo hi\r\n")  # edited on Windows
    run("vm", "ssh-configure", "shindo-gpu01", input="\n\ny\nn\n")  # user, key, confirm, no Include
    r = run("vm", "init", "shindo-gpu01", "--script", str(script))
    assert r.exit_code == 0 and out(r)["changed"] is True, r.output
    (command, sent, name), = init_runs
    assert command[0] == "ssh" and "HostName=198.51.100.1" in command and (sent, name) == (b"echo hi\n", "shindo-gpu01")


def test_init_only_for_my_vms_and_humans(fake, run, init_runs, monkeypatch):
    initvm.write_template()
    assert run("vm", "init", "tanaka-exp").exit_code == 10
    monkeypatch.setattr(cli_mod.ui, "is_interactive", lambda: False)
    assert run("vm", "init", "shindo-gpu01").exit_code == 11
    assert init_runs == [] and fake.mutations() == []


def _create_then(run, monkeypatch, answers):
    """Runs create with default settings, then the answers. Returns the result and what was done afterwards."""
    done = []
    monkeypatch.setattr(cli_mod, "_wait_status", lambda *a, **k: "PowerON")
    monkeypatch.setattr(cli_mod, "_reach", lambda app, v: done.append("ssh") or (None, ["ssh", "x"]))
    monkeypatch.setattr(cli_mod, "_run_init", lambda app, v, command, path, script: done.append(script))
    return run("vm", "create", input="a\n\n\n\n\n\n" + answers), done


@pytest.mark.parametrize("script, answers, expected", [
    (True, "n\ny\n", []),  # not started: nothing more is asked
    (True, "y\nn\ny\n", []),  # no SSH: init isn't asked
    (True, "y\ny\nn\ny\n", ["ssh"]),
    (True, "y\ny\ny\ny\n", ["ssh", initvm.TEMPLATE.encode()]),
    (True, "\n\n\ny\n", ["ssh", initvm.TEMPLATE.encode()]),  # the defaults do everything
    (True, "y\ny\ny\nn\n", []),  # declined at the end
    (False, "y\ny\ny\n", ["ssh"]),  # no init script yet
])
def test_create_asks_for_ssh_then_init(fake, run, interactive, ssh_home, monkeypatch, script, answers, expected):
    if script:
        initvm.write_template()
    r, done = _create_then(run, monkeypatch, answers)
    assert r.exit_code == 0, r.output
    assert done == expected
    assert ("init script?" in r.stderr) == (script and answers.startswith(("y\ny", "\n\n")))


def test_create_says_how_to_go_on_when_ssh_setup_fails(fake, run, interactive, ssh_home, monkeypatch):
    monkeypatch.setattr(cli_mod, "_wait_status", lambda *a, **k: "PowerON")

    def fail(app, v):
        raise ApiError("no free global IP")

    monkeypatch.setattr(cli_mod, "_reach", fail)
    r = run("vm", "create", input="a\n\n\n\n\n\ny\ny\ny\n")
    assert r.exit_code == 5 and "mdx vm ssh-configure shindo-a" in r.stderr
    assert out(r)["id"] == vm_uuid(99)  # the creation itself is still reported


@pytest.fixture
def vm_shell(monkeypatch, tmp_path):
    """Runs the part meant for the VM in a local shell, with an empty home directory."""
    home = tmp_path / "vm"
    home.mkdir()
    shown, codes = [], []

    def fake_ssh(args, script):
        r = subprocess.run(["sh", "-c", args[-1]], input=script, capture_output=True, env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, timeout=20)
        shown.append(r.stdout.decode())
        return codes.pop(0) if codes else r.returncode

    monkeypatch.setattr(initvm, "_ssh", fake_ssh)
    monkeypatch.setattr(initvm, "RETRY_INTERVAL", 0)
    return home, shown, codes


def test_init_on_the_vm(vm_shell):
    home, shown, codes = vm_shell
    initvm.run(["ssh", "x"], b"echo one; pwd; umask; echo done >>count", "x")
    assert "one\n" + str(home) in shown[0] and "0077" not in shown[0]
    with pytest.raises(MdxError, match="mdx vm init x"):
        initvm.run(["ssh", "x"], b"set -e; echo two; false; echo never", "x")
    assert "two" in shown[1] and "never" not in shown[1] and "exit status 1" in shown[1]

    # The connection is lost: the second connection follows the same run instead of repeating it.
    codes[:] = [255]
    initvm.run(["ssh", "x"], b"echo done >>count", "x")
    assert (home / "count").read_text() == "done\ndone\n" and len(shown) == 4
    codes[:] = [255, 255, 255]
    with pytest.raises(ApiError):
        initvm.run(["ssh", "x"], b"true", "x")


def test_init_survives_a_lost_connection_and_never_overlaps(vm_shell):
    home, shown, _ = vm_shell
    p = subprocess.Popen(["sh", "-c", initvm.REMOTE, "x", "first"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env={"HOME": str(home), "PATH": "/usr/bin:/bin"})
    p.stdin.write(b"echo started; sleep 2; echo finished")
    p.stdin.close()
    log = home / ".mdx-init" / "log"
    deadline = time.monotonic() + 10
    while not (log.exists() and "started" in log.read_text() and (home / ".mdx-init" / "id").exists()):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    p.kill()
    p.wait()
    initvm.run(["ssh", "x"], b"echo other", "x")
    assert "earlier run" in shown[0] and "finished" in shown[0] and "other" not in shown[0]


def test_init_template_is_valid_bash():
    subprocess.run(["bash", "-n"], input=initvm.TEMPLATE.encode(), check=True)


# ---- completion -----------------------------------------------------------------------

from click.shell_completion import ShellComplete  # noqa: E402

from mdxcli import completion  # noqa: E402


def _tab(*args):
    *before, incomplete = args
    return [c.value for c in ShellComplete(cli_mod.cli, {}, "mdx", "_MDX_COMPLETE").get_completions(before, incomplete)]


def test_tab_offers_my_vms_and_aliases(fake, run):
    run("vm", "alias", "shindo-gpu01", "train")
    assert _tab("vm", "down", "") == ["shindo-gpu01", "shindo-old", "train"]
    assert _tab("vm", "login", "t") == ["train"]  # not tanaka's
    assert "tanaka-exp" in _tab("vm", "describe", "t")  # reading is fine
    assert _tab("vm", "log") == ["login"]


def test_tab_uses_the_names_seen_last_time(fake, run, monkeypatch):
    run("vm", "list")
    before = len(fake.calls)
    assert "shindo-old" in _tab("vm", "up", "shindo-o") and len(fake.calls) == before
    monkeypatch.setattr(completion, "MAX_AGE", 0)
    fake.vms.pop(vm_uuid(2))
    assert _tab("vm", "up", "shindo-o") == [] and len(fake.calls) > before
    monkeypatch.setattr(completion.vms, "list_vms", lambda *a: 1 / 0)  # offline: old names
    assert _tab("vm", "up", "shindo-g") == ["shindo-gpu01"]


def test_tab_is_silent_without_settings_and_changes_nothing(fake, tmp_path, capfd):
    (tmp_path / "token").unlink()
    assert _tab("vm", "up", "") == []
    (tmp_path / "config.toml").unlink()
    assert _tab("vm", "up", "") == []
    assert fake.mutations() == [] and capfd.readouterr() == ("", "")


def test_tab_never_offers_names_the_shell_would_run(fake):
    for i, name in enumerate(("x$(reboot)", "x;ls", "x y", "-x", "x`id`")):
        fake.vms[vm_uuid(50 + i)] = {"uuid": vm_uuid(50 + i), "name": name, "status": "PowerON"}
    assert _tab("vm", "describe", "x") == [] and not any(n.startswith("-x") for n in _tab("vm", "describe", "-"))


def test_completion_setup_adds_one_line_once(fake, run, interactive, monkeypatch, tmp_path):
    monkeypatch.setenv("SHELL", "/bin/bash")
    rc = tmp_path / "home" / ".bashrc"
    rc.write_text("alias ll='ls -l'")  # no newline at the end
    run("completion", input="n\n")
    assert rc.read_text() == "alias ll='ls -l'"
    for _ in range(2):
        assert run("completion", input="\n").exit_code == 0
    assert rc.read_text() == f"alias ll='ls -l'\n\n{completion.NOTE}\n{completion.rc_line('bash')}\n"
    subprocess.run(["bash", "-c", f". {rc}; complete -p mdx"], check=True, capture_output=True)


def test_completion_needs_a_human_to_change_files(fake, run, tmp_path):
    assert run("completion", "zsh").exit_code == 11
    assert "compdef" in run("completion", "zsh", "--print").stdout
    assert not (tmp_path / "home" / ".zshrc").exists()


# ---- ssh-configure without a terminal ---------------------------------------------------


def test_ssh_configure_with_yes_works_without_a_terminal(fake, run, ssh_home):
    conf = ssh_home / ".ssh" / "config"
    conf.write_text(OWN_CONFIG)
    assert out(run("vm", "ssh-configure", "shindo-gpu01", "--dry-run"))["changed"] is False
    assert run("vm", "ssh-configure", "shindo-gpu01").exit_code == 11  # not approved yet
    assert fake.mutations() == []

    r = run("vm", "ssh-configure", "shindo-gpu01", "--yes")
    assert r.exit_code == 0 and out(r)["changed"] is True, r.output
    assert (fake.dnats[-1]["dst_address"], fake.acls[-1]["src_address"]) == ("10.0.0.1", "203.0.113.5")
    assert conf.read_text() == OWN_CONFIG  # the user's own file is left alone
    assert "Open SSH to the internet" in r.stderr

    dnats, acls = len(fake.dnats), len(fake.acls)
    assert run("vm", "ssh-configure", "shindo-gpu01", "--remove").exit_code == 11
    assert out(run("vm", "ssh-configure", "shindo-gpu01", "--remove", "--yes"))["changed"] is True
    assert (len(fake.dnats), len(fake.acls)) == (dnats - 1, acls - 1)


def test_ssh_configure_yes_has_limits(fake, run, ssh_home):
    assert run("vm", "ssh-configure", "tanaka-exp", "--yes").exit_code == 10
    (ssh_home / ".ssh" / "config").write_text("Host shindo-gpu01\n  HostName 192.0.2.1\n")
    assert run("vm", "ssh-configure", "shindo-gpu01", "--yes").exit_code == 11  # the user has settings of their own
    assert run("vm", "login", "shindo-gpu01").exit_code == 11
    assert fake.mutations() == []


# ---- down releases the global IP --------------------------------------------------------


def _with_ssh(fake, run):
    """shindo-gpu01 with a DNAT and an ACL rule made by mdx. Returns the DNATs and rules that were there before."""
    before = ([dict(d) for d in fake.dnats], [dict(a) for a in fake.acls])
    assert run("vm", "ssh-configure", "shindo-gpu01", "--yes").exit_code == 0
    fake.vms[vm_uuid(1)]["vmware_tools"] = {"status": "最新バージョンが実行されています"}
    assert len(fake.dnats) == len(before[0]) + 1 and len(fake.acls) == len(before[1]) + 1
    return before


def test_down_releases_what_mdx_made_and_remembers_the_login(fake, run, ssh_home):
    before = _with_ssh(fake, run)
    r = run("vm", "down", "shindo-gpu01", "--dry-run")
    assert out(r)["released_ip"] == "198.51.100.1" and len(fake.dnats) == len(before[0]) + 1
    r = run("vm", "down", "shindo-gpu01", "--yes", "--wait")
    assert (out(r)["status_after"], out(r)["released_ip"]) == ("Deallocated", "198.51.100.1")
    assert (fake.dnats, fake.acls) == before
    assert _state()["user"] == "mdx-user01" and _state()["identity_file"] and not _state()["host"]
    assert "Host shindo-gpu01" not in ssh.ssh_config_path().read_text()

    # and it can be set up again
    fake.free_ips.append("198.51.100.1")
    assert run("vm", "up", "shindo-gpu01", "--yes", "--wait").exit_code == 0
    assert out(run("vm", "ssh-configure", "shindo-gpu01", "--yes"))["changed"] is True
    assert len(fake.dnats) == len(before[0]) + 1


def test_down_declined_and_other_power_commands_keep_the_global_ip(fake, run, ssh_home, monkeypatch):
    before = _with_ssh(fake, run)
    assert run("vm", "down", "shindo-gpu01").exit_code == 11
    with monkeypatch.context() as m:
        m.setattr(cli_mod.ui, "is_interactive", lambda: True)
        r = run("vm", "down", "shindo-gpu01", input="n\n")
        assert "198.51.100.1" in r.stderr and r.exit_code == 0
    run("vm", "reboot", "shindo-gpu01", "--yes")
    run("vm", "shutdown", "shindo-gpu01", "--yes")
    assert len(fake.dnats) == len(before[0]) + 1


def test_down_cleans_up_after_mdx_deallocated_the_vm_itself(fake, run, ssh_home):
    before = _with_ssh(fake, run)
    fake.vms[vm_uuid(1)]["status"] = "Deallocated"
    assert run("vm", "down", "shindo-gpu01").exit_code == 11
    assert out(run("vm", "down", "shindo-gpu01", "--yes"))["released_ip"] == "198.51.100.1"
    assert (fake.dnats, fake.acls) == before
    assert "released_ip" not in out(run("vm", "down", "shindo-gpu01"))  # nothing left to do


def test_down_leaves_a_dnat_that_was_changed_on_the_portal(fake, run, ssh_home):
    _with_ssh(fake, run)
    fake.dnats[-1]["dst_address"] = "10.0.0.77"  # now someone else's
    assert out(run("vm", "down", "shindo-gpu01", "--yes"))["released_ip"] is None
    assert fake.dnats[-1]["dst_address"] == "10.0.0.77"
