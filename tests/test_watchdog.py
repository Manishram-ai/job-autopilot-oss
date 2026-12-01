"""The watchdog frees jobs left behind by a dead apply run and restarts a stalled apply cycle. No launchd calls."""

from __future__ import annotations

import time

import pytest

import autopilot.config as config
from autopilot import db, watchdog


class FakeSettings:
    def __init__(self, apply_cfg=None):
        self._apply = {"enabled": True, "dry_run": False, "timeout_minutes": 12} | (apply_cfg or {})

    def section(self, name):
        return {"apply": self._apply, "notify": {"events": []}}.get(name, {})


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    fake = FakeSettings()
    monkeypatch.setattr(watchdog, "settings", lambda: fake)
    monkeypatch.setattr("autopilot.notify.settings", lambda: fake)
    return db.connect(), fake


def _applying(conn, minutes_ago: float, company="Acme") -> int:
    url = f"https://boards.greenhouse.io/{company.lower()}/jobs/1"
    jid, _ = db.upsert_job(conn, url, {"url": url, "source": "t", "ats": "greenhouse", "company": company, "title": "SWE"})
    t = int((time.time() - minutes_ago * 60) * 1000)
    db.set_status(conn, jid, "applying", locked_by="worker-0", locked_at=t)
    return jid


def test_stuck_job_goes_back_to_the_queue(env):
    conn, _ = env
    jid = _applying(conn, 30)
    fixed = watchdog.check(conn, running=False, kickstart=lambda: True)
    assert db.get_job(conn, jid)["status"] == "tailored"
    assert any("released stuck job" in f for f in fixed)


def test_job_of_a_live_run_or_waiting_for_a_code_is_left_alone(env):
    conn, _ = env
    young = _applying(conn, 5, "Young")
    waiting = _applying(conn, 30, "Coder")
    db.add_needs_user(conn, waiting, "security_code", "waiting for the code")
    old_live = _applying(conn, 30, "Live")
    assert watchdog.check(conn, running=False, kickstart=lambda: True) == [f"released stuck job {old_live} (Live)"]
    assert db.get_job(conn, young)["status"] == "applying"
    assert db.get_job(conn, waiting)["status"] == "applying"


def test_nothing_released_while_an_apply_tick_runs(env):
    conn, _ = env
    jid = _applying(conn, 30)
    assert watchdog.check(conn, running=True, kickstart=lambda: True) == []
    assert db.get_job(conn, jid)["status"] == "applying"


def test_stalled_apply_cycle_is_restarted(env):
    conn, _ = env
    kicked = []
    db.kv_set(conn, "apply_tick_at", str(time.time() - 20 * 60))
    fixed = watchdog.check(conn, running=False, kickstart=lambda: kicked.append(1) or True)
    assert kicked and "restarted it" in fixed[0]
    db.kv_set(conn, "apply_tick_at", str(time.time() - 60))
    assert watchdog.check(conn, running=False, kickstart=lambda: kicked.append(1) or True) == []


def test_paused_or_dry_run_does_nothing(env):
    conn, fake = env
    jid = _applying(conn, 30)
    db.kv_set(conn, "llm_backoff_until", str(time.time() + 3600))
    assert watchdog.check(conn, running=False, kickstart=lambda: True) == []
    db.kv_set(conn, "llm_backoff_until", "0")
    db.kv_set(conn, "paused_until", str(time.time() + 3600))
    assert watchdog.check(conn, running=False, kickstart=lambda: True) == []
    db.kv_set(conn, "paused_until", "0")
    fake._apply["dry_run"] = True
    assert watchdog.check(conn, running=False, kickstart=lambda: True) == []
    assert db.get_job(conn, jid)["status"] == "applying"


def test_restart_falls_back_to_reloading_the_agent_when_kickstart_hangs(monkeypatch):
    import subprocess
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd[1])
        if cmd[1] == "kickstart":
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(watchdog.subprocess, "run", fake_run)
    assert watchdog._kickstart() is True
    assert calls == ["kickstart", "bootout", "bootstrap"]


def test_restart_stops_at_kickstart_when_it_works(monkeypatch):
    import subprocess
    calls = []
    monkeypatch.setattr(watchdog.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd[1]) or subprocess.CompletedProcess(cmd, 0))
    assert watchdog._kickstart() is True
    assert calls == ["kickstart"]


def test_paused_tick_skips_every_stage_but_keeps_apply_alive(env, monkeypatch):
    from typer.testing import CliRunner

    import autopilot.cli as cli
    import autopilot.discovery as discovery

    conn, _ = env
    monkeypatch.setattr(cli, "settings", lambda: FakeSettings())
    monkeypatch.setattr(discovery, "run_discovery", lambda *a, **k: pytest.fail("discovery ran while paused"))
    db.kv_set(conn, "paused_until", str(time.time() + 3600))
    db.kv_set(conn, "apply_tick_at", "0")
    for stage in ("discover", "pipeline", "apply", "all"):
        assert CliRunner().invoke(cli.app, ["tick", "--stage", stage]).exit_code == 0
    assert float(db.kv_get(conn, "apply_tick_at", "0")) > time.time() - 60
    assert db.kv_get(conn, "last_ats_scan", None) is None
