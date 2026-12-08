from __future__ import annotations

import json

from conftest import PROJECT, vm_uuid

from mdxcli import audit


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


def test_deploy_registers_vm(fake, run, tmp_path):
    spec = tmp_path / "spec.yaml"
    spec.write_text("vm_name: anything-new\npack_type: cpu\n")
    r = run("vm", "deploy", "--spec", str(spec), "--yes", "--wait")
    assert r.exit_code == 0, r.output
    assert out(r)["id"] == vm_uuid(99)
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
    r = run("configure", input="tok\nshindo\nshindo-\n")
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
    assert r.stdout.splitlines()[:2] == ["  ●  shindo-gpu01  Running", "  ○  shindo-old    Stopped"]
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
    assert "Start  someone@example.ac.jp" in text("vm", "history", "shindo-gpu01")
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
    assert "vm_name: shindo-new" in text("vm", "deploy", "--spec", str(spec), "--dry-run")
    assert "Creation requested" in text("vm", "deploy", "--spec", str(spec), "--yes")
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


def test_report_not_needed_refreshed_and_off(fake, run, monkeypatch, capsys):
    _save_token(fake, run, 150)
    code, stdout, stderr = _main(monkeypatch, capsys, "vm", "list")
    assert code == 0 and "Token refresh: not needed (2h 30m left)" in stderr
    assert "Token refresh" not in stdout
    _save_token(fake, run, 60)
    assert "Token refresh: done" in _main(monkeypatch, capsys, "vm", "list")[2]
    run("configure", "set", "auto_refresh", "false")
    assert "Token refresh: off" in _main(monkeypatch, capsys, "vm", "list")[2]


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
