"""Engine choice (llm.engine: claude | codex). No CLI is run: subprocess is faked."""

from __future__ import annotations

import pytest

from autopilot import llm


class FakeSettings:
    def __init__(self, llm_cfg=None):
        self._llm = llm_cfg

    def section(self, name):
        return (self._llm or {}) if name == "llm" else {}


@pytest.fixture
def use(monkeypatch):
    def _use(cfg):
        monkeypatch.setattr("autopilot.config.settings", lambda: FakeSettings(cfg))
    return _use


@pytest.mark.parametrize("cfg, want", [
    (None, "claude"),
    ({}, "claude"),
    ({"engine": "claude"}, "claude"),
    ({"engine": "Codex "}, "codex"),
    ({"engine": "gemini"}, "claude"),  # unknown falls back instead of breaking every call
])
def test_engine_choice(use, cfg, want):
    use(cfg)
    assert llm.engine() == want


def test_labels_and_login_hints(use):
    use({"engine": "codex"})
    assert (llm.engine_label(), llm.login_hint()) == ("Codex", "codex login")
    assert (llm.engine_label("claude"), llm.login_hint("claude")) == ("Claude Code", "claude auth login")


# ------------------------------------------------------------------ Codex command line (subprocess faked)

import json  # noqa: E402
import subprocess  # noqa: E402
from pathlib import Path  # noqa: E402

EVENTS_OK = "\n".join(json.dumps(e) for e in [
    {"type": "thread.started", "thread_id": "th-1"},
    {"type": "item.completed", "item": {"type": "agent_message"}},
    {"type": "turn.completed", "usage": {"input_tokens": 12500, "output_tokens": 40}},
])


@pytest.fixture
def codex(use, monkeypatch, tmp_path):
    use({"engine": "codex", "codex_models": {"sonnet": "gpt-test", "haiku": ""}})
    monkeypatch.setattr("autopilot.config.DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(llm, "codex_bin", lambda: "codex")
    calls = []

    def respond(answer="", stdout=EVENTS_OK, stderr="", code=0):
        def fake_run(args, input=None, cwd=None, env=None, **kw):
            calls.append({"args": args, "input": input, "cwd": cwd, "env": env,
                          "schema": json.loads(Path(args[args.index("--output-schema") + 1]).read_text())
                          if "--output-schema" in args else None})
            if answer:
                Path(args[args.index("-o") + 1]).write_text(answer)
            return subprocess.CompletedProcess(args, code, stdout, stderr)
        monkeypatch.setattr(llm.subprocess, "run", fake_run)
    return calls, respond


def _pairs(args, flag):
    return [args[i + 1] for i, a in enumerate(args) if a == flag]


def test_codex_json_task_is_locked_down(codex):
    calls, respond = codex
    respond(answer='{"score": 80}')
    schema = {"type": "object", "properties": {"score": {"type": "integer"}}, "required": ["score"],
              "additionalProperties": False}
    res = llm.run_claude("Score this job.", schema=schema, model="sonnet", system="You are a recruiter.", tools=None)
    a = calls[0]["args"]
    assert a[:2] == ["codex", "exec"] and a[-1] == "-"
    for flag in ("--ignore-user-config", "--ignore-rules", "--strict-config", "--skip-git-repo-check", "--ephemeral",
                 "--json"):
        assert flag in a
    for feature in ("shell_tool", "view_image", "multi_agent", "apps", "plugins"):
        assert feature in _pairs(a, "--disable")
    cfg = _pairs(a, "-c")
    for want in ('sandbox_mode="read-only"', 'approval_policy="never"', 'web_search="disabled"',
                 "project_doc_max_bytes=0", "skills.include_instructions=false", 'model_reasoning_effort="medium"'):
        assert want in cfg
    assert _pairs(a, "-m") == ["gpt-test"]
    assert calls[0]["schema"] == schema
    assert calls[0]["input"].startswith("You are a recruiter.") and calls[0]["input"].endswith("Score this job.")
    assert (res.data, res.session_id, res.cost_usd) == ({"score": 80}, "th-1", 0.0)


def test_codex_alias_without_a_model_uses_codex_default(codex):
    calls, respond = codex
    respond(answer='{"ok": true}')
    llm.run_claude("x", schema={"type": "object"}, model="haiku")
    a = calls[0]["args"]
    assert "-m" not in a and 'model_reasoning_effort="low"' in _pairs(a, "-c")


def test_codex_agent_gets_only_its_mcp_servers_and_can_resume(codex):
    calls, respond = codex
    respond(answer='{"status": "ready"}')
    mcp = {"mcpServers": {
        "playwright": {"command": "/repo/node_modules/.bin/playwright-mcp", "args": ["--cdp-endpoint", "http://127.0.0.1:9310"]},
        "autopilot": {"command": "/venv/bin/python", "args": ["-m", "autopilot.apply.tools_server"],
                      "env": {"AP_JOB_ID": "7", "AP_HOME": "/repo"}},
    }}
    res = llm.run_claude("Fill the form.", schema={"type": "object"}, model="sonnet", tools=None, mcp_config=mcp,
                         allowed_tools=["mcp__playwright", "mcp__autopilot"], persist=True,
                         env_extra={"MCP_TOOL_TIMEOUT": str(32 * 60 * 1000)})
    cfg = _pairs(calls[0]["args"], "-c")
    assert 'mcp_servers.playwright.command="/repo/node_modules/.bin/playwright-mcp"' in cfg
    assert 'mcp_servers.playwright.args=["--cdp-endpoint", "http://127.0.0.1:9310"]' in cfg
    assert 'mcp_servers.autopilot.env={"AP_JOB_ID" = "7", "AP_HOME" = "/repo"}' in cfg
    for srv in ("playwright", "autopilot"):
        assert f'mcp_servers.{srv}.default_tools_approval_mode="approve"' in cfg
        assert f"mcp_servers.{srv}.required=true" in cfg
        assert f"mcp_servers.{srv}.tool_timeout_sec=1920" in cfg
    assert not any("enabled_tools" in c for c in cfg)  # whole servers allowed, as with Claude's allowedTools
    assert "--ephemeral" not in calls[0]["args"]      # kept so the fix-and-resend step can resume it

    respond(answer='{"status": "ready"}')
    llm.run_claude("Fix the phone number.", schema={"type": "object"}, mcp_config=mcp, resume=res.session_id)
    a = calls[1]["args"]
    assert a[:3] == ["codex", "exec", "resume"] and a[-2:] == ["th-1", "-"]


def test_codex_single_tool_allow_list(codex):
    calls, respond = codex
    respond(answer="{}")
    mcp = {"mcpServers": {"pw": {"command": "pw", "args": []}}}
    llm.run_claude("x", schema={"type": "object"}, mcp_config=mcp, allowed_tools=["mcp__pw__browser_click"])
    assert 'mcp_servers.pw.enabled_tools=["browser_click"]' in _pairs(calls[0]["args"], "-c")


@pytest.mark.parametrize("stdout, stderr, exc", [
    (json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again later."}}), "",
     llm.UsageLimited),
    ("", "Error: Not logged in. Run codex login", llm.NotLoggedIn),
    (json.dumps({"type": "error", "message": "unknown configuration field `tools.update_plan`"}), "", llm.LLMError),
])
def test_codex_failures_are_classified(codex, stdout, stderr, exc):
    calls, respond = codex
    respond(stdout=stdout, stderr=stderr, code=1)
    with pytest.raises(exc):
        llm.run_claude("x", schema={"type": "object"})


def test_codex_never_gets_builtin_tools(codex):
    with pytest.raises(llm.LLMError):
        llm.run_claude("x", tools=["Bash"])


def test_toml_values_for_overrides():
    assert llm._toml("C:\\Users\\me\\job autopilot") == '"C:\\\\Users\\\\me\\\\job autopilot"'
    assert llm._toml({"PROGRAMFILES(X86)": "x"}) == '{"PROGRAMFILES(X86)" = "x"}'
    assert llm._toml([1, True, "a"]) == '[1, true, "a"]'


def test_init_engine_option_rewrites_only_llm_engine(tmp_path, monkeypatch):
    from autopilot import cli

    monkeypatch.setattr(cli, "CONFIG_DIR", tmp_path)
    example = (Path(__file__).parents[1] / "config" / "search.example.yaml").read_text()
    (tmp_path / "search.yaml").write_text(example)
    cli._set_engine("Codex")
    out = (tmp_path / "search.yaml").read_text()
    assert "  engine: codex\n" in out and out.count("engine: codex") == 1
    assert "linkedin_engine: agent" in out  # the other *engine key is untouched
    assert out.replace("engine: codex", "engine: claude") == example

    (tmp_path / "search.yaml").write_text("search:\n  titles: [x]\n")  # an older file without an llm section
    cli._set_engine("codex")
    assert (tmp_path / "search.yaml").read_text().startswith("llm:\n  engine: codex\n")
    with pytest.raises(Exception):
        cli._set_engine("gemini")
