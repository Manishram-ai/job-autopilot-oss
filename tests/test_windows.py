"""Windows code paths, run on any OS by pretending to be Windows. No PowerShell, Task Scheduler or Credential
Manager is touched: every call that would reach Windows is faked and checked."""

from __future__ import annotations

import subprocess
import sys
import types

import pytest

from autopilot import cli, config, osutil, secrets, watchdog


@pytest.fixture(autouse=True)
def tmp_data(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")


@pytest.fixture
def windows(monkeypatch):
    for mod in (osutil, cli, secrets, watchdog):
        monkeypatch.setattr(mod, "IS_WINDOWS", True, raising=False)
    monkeypatch.setattr(osutil, "IS_MAC", False)
    monkeypatch.setattr(cli, "IS_MAC", False)


def test_chrome_is_found_under_program_files(windows, tmp_path, monkeypatch):
    exe = tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
    monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "nothing-here"))
    monkeypatch.setattr(osutil.shutil, "which", lambda name: None)
    assert osutil.chrome_path() == str(exe)


def test_npm_shims_and_mcp_servers_go_through_cmd(windows, tmp_path):
    shim = osutil.node_bin(tmp_path, "playwright-mcp")
    assert shim.name == "playwright-mcp.cmd"
    assert osutil.mcp_command(shim, ["--cdp-endpoint", "x"]) == ("cmd", ["/c", str(shim), "--cdp-endpoint", "x"])
    assert osutil.mcp_command(sys.executable, ["-m", "y"]) == (sys.executable, ["-m", "y"])


def test_posix_mcp_command_is_unchanged(tmp_path):
    shim = tmp_path / "playwright-mcp"
    assert osutil.mcp_command(shim, ["a"]) == (str(shim), ["a"])


def test_find_and_kill_chrome_by_debugging_port(windows, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        out = ("4242 chrome.exe --remote-debugging-port=9310 --headless=new\n" if cmd[0] == "powershell" else "")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(osutil.subprocess, "run", fake_run)
    assert osutil.find_processes("remote-debugging-port=9310") == [
        (4242, "chrome.exe --remote-debugging-port=9310 --headless=new")]
    ps = calls[0][-1]
    assert "$_.ProcessId -ne $PID" in ps and "Contains('remote-debugging-port=9310')" in ps

    calls.clear()
    osutil.kill_matching("remote-debugging-port=9310", force=True)
    assert calls[-1] == ["taskkill", "/PID", "4242", "/T", "/F"]


def test_file_lock_is_exclusive_between_handles(tmp_path):
    path = tmp_path / "x.lock"
    with open(path, "w") as a, open(path, "w") as b:
        assert osutil.try_lock(a)
        assert not osutil.try_lock(b)
        osutil.unlock(a)
        assert osutil.try_lock(b)
        osutil.unlock(b)


def test_secrets_use_credential_manager(windows, monkeypatch):
    store = {}
    monkeypatch.setattr(secrets, "_wincred_write", lambda target, user, value: store.__setitem__(target, value))
    monkeypatch.setattr(secrets, "_wincred_read", lambda target: store.get(target))
    monkeypatch.setattr(secrets.subprocess, "run", lambda *a, **k: pytest.fail("no `security` on Windows"))
    secrets.set_secret("imap-password", "abcd efgh")
    assert store == {"job-autopilot-secret:imap-password": "abcd efgh"}
    assert secrets.get_secret("imap-password") == "abcd efgh"
    pw, created = secrets.site_password("acme.wd5.myworkdayjobs.com")
    assert created and store["job-autopilot:_ats-accounts"] == pw
    assert secrets.site_password("other.host", create=False) == (pw, False)


def test_task_definition_runs_windowless_once_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ROOT", tmp_path / "it's here")
    ps = cli._windows_task("apply", ["tick", "--stage", "apply"], 2)
    assert "pythonw.exe" in ps and "-X utf8 -m autopilot.winrun" in ps and "tick --stage apply" in ps
    assert "-RepetitionInterval (New-TimeSpan -Minutes 2)" in ps
    assert "-MultipleInstances IgnoreNew" in ps
    assert "-TaskPath '\\job-autopilot\\' -TaskName 'apply'" in ps
    assert "it''s here" in ps  # an apostrophe in a path is escaped for PowerShell
    assert "-Daily -At 9pm" in cli._windows_task("report", ["report", "--notify"], None)


def test_schedule_install_and_uninstall_use_task_scheduler(windows, monkeypatch):
    scripts = []
    monkeypatch.setattr(cli, "_powershell", lambda s: scripts.append(s) or subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: pytest.fail("no launchctl on Windows"))
    cli.schedule_install()
    names = [s.split("-TaskName '")[1].split("'")[0] for s in scripts]
    assert names == ["discover", "pipeline", "apply", "report"]
    scripts.clear()
    cli.schedule_uninstall()
    assert "Unregister-ScheduledTask" in scripts[0]


def test_watchdog_restarts_the_apply_task(windows, monkeypatch):
    calls = []
    monkeypatch.setattr(watchdog.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    assert watchdog._kickstart() is True
    assert calls == [["schtasks", "/Run", "/TN", "\\job-autopilot\\apply"]]


def test_ap_reruns_itself_in_utf8_mode(windows, monkeypatch):
    seen = {}
    def fake_exit(code):
        seen["exit"] = code
        raise SystemExit(code)

    fake_sys = types.SimpleNamespace(flags=types.SimpleNamespace(utf8_mode=0), executable="C:/venv/python.exe",
                                     argv=["ap", "doctor"], exit=fake_exit)
    monkeypatch.setattr(cli, "sys", fake_sys)
    monkeypatch.setattr(cli.subprocess, "call", lambda cmd, env: seen.update(cmd=cmd, env=env) or 0)
    monkeypatch.setattr(cli, "app", lambda: pytest.fail("must re-run, not continue in cp1252"))
    with pytest.raises(SystemExit):
        cli.main()
    assert seen["cmd"] == ["C:/venv/python.exe", "-X", "utf8", "-m", "autopilot.cli", "doctor"]
    assert seen["env"]["PYTHONUTF8"] == "1" and seen["exit"] == 0


def test_scheduled_run_logs_to_file_and_hides_console_windows(tmp_path, monkeypatch):
    from autopilot import winrun

    monkeypatch.setattr(subprocess.Popen, "__init__", subprocess.Popen.__init__)  # restored after the test
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    log = tmp_path / "apply.log"
    monkeypatch.setattr(sys, "argv", ["winrun", str(log), "tick", "--stage", "apply"])
    got = {}

    def fake_app(args, prog_name):
        print("cycle ran")
        got["args"] = args
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        raise SystemExit(0)

    monkeypatch.setattr(cli, "app", fake_app)
    with pytest.raises(SystemExit) as e:
        winrun.main()
    assert e.value.code == 0
    assert got["args"] == ["tick", "--stage", "apply"]
    assert "cycle ran" in log.read_text()


def test_npm_cmd_shim_runs_its_script_with_node(windows, tmp_path, monkeypatch):
    """npm's codex.cmd / claude.cmd would let cmd.exe re-parse prompts and -c overrides; run the JS directly."""
    bin_dir = tmp_path / "npm"
    script = bin_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    script.parent.mkdir(parents=True)
    script.write_text("")
    shim = bin_dir / "codex.cmd"
    shim.write_text('@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\n'
                    'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
                    '"%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n')
    monkeypatch.setattr(osutil.shutil, "which", lambda name: "C:/node/node.exe" if name == "node" else None)
    assert osutil.cli_command(str(shim)) == ["C:/node/node.exe", str(script)]
    assert osutil.cli_command("C:/Users/me/.local/bin/claude.exe") == ["C:/Users/me/.local/bin/claude.exe"]


def test_non_windows_cli_is_started_as_is(tmp_path):
    assert osutil.cli_command("/opt/homebrew/bin/codex") == ["/opt/homebrew/bin/codex"]
