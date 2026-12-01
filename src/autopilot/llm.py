"""Headless AI calls on your own plan, no API key: Claude Code (`claude -p`) or OpenAI Codex (`codex exec`),
chosen with `llm.engine` in config/search.yaml.

Every call runs in an empty scratch directory with user/project settings ignored, so nothing from this repo's
AGENTS.md / CLAUDE.md or your personal CLI config leaks into job-application prompts. Calls get no built-in tools
(no shell, no file access, no web search); the form-filling agent gets only the MCP tools it is handed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import data_path
from .osutil import cli_command


class LLMError(RuntimeError):
    pass


class UsageLimited(LLMError):
    """Claude Code subscription limit or rate limit. Back off and retry later."""


class NotLoggedIn(LLMError):
    pass


ENGINES = {"claude": ("Claude Code", "claude auth login"), "codex": ("Codex", "codex login")}


def engine() -> str:
    """Which AI CLI does the work: `llm.engine` in config/search.yaml, "claude" (default) or "codex"."""
    from .config import settings

    e = str((settings().section("llm") or {}).get("engine") or "claude").strip().lower()
    return e if e in ENGINES else "claude"


def engine_label(e: str | None = None) -> str:
    return ENGINES[e or engine()][0]


def login_hint(e: str | None = None) -> str:
    """The command that signs the engine's CLI in."""
    return ENGINES[e or engine()][1]


@dataclass
class LLMResult:
    data: Any
    text: str
    session_id: str | None
    cost_usd: float = 0.0
    num_turns: int = 0
    raw: dict = field(default_factory=dict)


def claude_bin() -> str:
    path = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude" + (".exe" if os.name == "nt" else ""))
    if not Path(path).exists():
        raise LLMError("Claude Code CLI not found. Install it: https://docs.claude.com/claude-code")
    return path


_LIMIT_MARKERS = ("usage limit", "rate limit", "rate_limit", "overloaded", "429", "limit reached", "quota")


def run_claude(
    prompt: str,
    *,
    schema: dict | None = None,
    model: str = "sonnet",
    system: str | None = None,
    tools: list[str] | None = None,
    mcp_config: dict | None = None,
    allowed_tools: list[str] | None = None,
    session_id: str | None = None,
    resume: str | None = None,
    timeout: int = 600,
    cwd: Path | None = None,
    log_name: str | None = None,
    persist: bool = False,
    env_extra: dict[str, str] | None = None,
) -> LLMResult:
    """Run one headless agent turn on the configured engine and return its (structured) result.

    The name stays `run_claude` for history; with `llm.engine: codex` the same call runs on Codex. `model` takes the
    Claude aliases (sonnet / haiku / opus), which Codex maps through `llm.codex_models`, or an engine's own model name.
    """
    kw = dict(schema=schema, model=model, system=system, tools=tools, mcp_config=mcp_config,
              allowed_tools=allowed_tools, session_id=session_id, resume=resume, timeout=timeout, cwd=cwd,
              log_name=log_name, persist=persist, env_extra=env_extra)
    if engine() == "codex":
        return _run_codex(prompt, **kw)
    return _run_claude_cli(prompt, **kw)


def _run_claude_cli(
    prompt: str,
    *,
    schema: dict | None = None,
    model: str = "sonnet",
    system: str | None = None,
    tools: list[str] | None = None,
    mcp_config: dict | None = None,
    allowed_tools: list[str] | None = None,
    session_id: str | None = None,
    resume: str | None = None,
    timeout: int = 600,
    cwd: Path | None = None,
    log_name: str | None = None,
    persist: bool = False,
    env_extra: dict[str, str] | None = None,
) -> LLMResult:
    """Run one headless Claude Code turn and return its (structured) result.

    tools=None or [] disables every built-in tool (pure text/JSON generation).
    mcp_config + allowed_tools give the agent exactly those MCP tools and nothing else.
    """
    args = [*cli_command(claude_bin()), "-p", "--model", model, "--output-format", "json",
            "--setting-sources", "", "--strict-mcp-config", "--permission-mode", "dontAsk"]
    args += ["--tools", ",".join(tools) if tools else ""]
    if not persist and not session_id and not resume:
        args.append("--no-session-persistence")  # don't litter ~/.claude/projects with one-shot transcripts
    if schema:
        args += ["--json-schema", json.dumps(schema)]
    if system:
        args += ["--append-system-prompt", system]
    tmpdir = None
    if mcp_config:
        tmpdir = tempfile.mkdtemp(prefix="ap-mcp-")
        cfg = Path(tmpdir) / "mcp.json"
        cfg.write_text(json.dumps(mcp_config))
        args += ["--mcp-config", str(cfg)]
    if allowed_tools:
        args += ["--allowedTools", ",".join(allowed_tools)]
    if session_id:
        args += ["--session-id", session_id]
    if resume:
        args += ["--resume", resume]

    workdir = cwd or Path(tempfile.mkdtemp(prefix="ap-run-"))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"))}
    env.update(env_extra or {})
    try:
        proc = subprocess.run(
            args, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=workdir, env=env,
        )
    except subprocess.TimeoutExpired as e:
        raise LLMError(f"claude -p timed out after {timeout}s") from e
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
        if cwd is None:
            shutil.rmtree(workdir, ignore_errors=True)

    out = (proc.stdout or "").strip()
    if log_name:
        data_path("logs", "llm", f"{log_name}.json").write_text(out or proc.stderr)
    try:
        env_json = json.loads(out.splitlines()[-1]) if out else {}
    except json.JSONDecodeError as e:
        raise LLMError(f"Unparseable claude output: {out[:500]} {proc.stderr[:500]}") from e

    text = str(env_json.get("result") or "")
    if env_json.get("is_error") or proc.returncode != 0:
        low = (text + " " + (proc.stderr or "")).lower()
        if "authenticate" in low or "not logged in" in low or "oauth" in low:
            raise NotLoggedIn("Claude Code CLI is not signed in. Run: claude auth login")
        if any(m in low for m in _LIMIT_MARKERS):
            raise UsageLimited(text or proc.stderr[:300])
        raise LLMError(text or proc.stderr[:1000] or f"claude exited {proc.returncode}")

    data: Any = None
    if schema:
        data = env_json.get("structured_output")
        if data is None:
            data = _parse_json_text(text)
    return LLMResult(
        data=data,
        text=text,
        session_id=env_json.get("session_id"),
        cost_usd=float(env_json.get("total_cost_usd") or 0),
        num_turns=int(env_json.get("num_turns") or 0),
        raw=env_json,
    )


def _parse_json_text(text: str) -> Any:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1].rsplit("```", 1)[0]
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        start, end = t.find("{"), t.rfind("}")
        if start >= 0 and end > start:
            return json.loads(t[start : end + 1])
        raise LLMError(f"Expected JSON, got: {text[:300]}")


def auth_ok() -> bool:
    """The configured engine's CLI is installed and signed in."""
    try:
        if engine() == "codex":
            return subprocess.run([*cli_command(codex_bin()), "login", "status"], capture_output=True,
                                  timeout=30).returncode == 0
        out = subprocess.run([*cli_command(claude_bin()), "auth", "status"], capture_output=True, text=True,
                             timeout=30).stdout
        return bool(json.loads(out).get("loggedIn"))
    except Exception:
        return False


# ------------------------------------------------------------------ Codex (`codex exec`)

CODEX_TESTED_VERSION = "0.147"

# Every Codex call runs with these: no user config, rules, project docs or skills; read-only sandbox, never ask;
# no shell, web search, image viewing, sub-agents, apps, plugins, plan or user-input tools. What remains is a
# JavaScript isolate that can only call the MCP tools we pass, plus apply_patch, which a read-only sandbox rejects.
# --strict-config makes a key renamed in a newer Codex fail the call loudly instead of silently leaving a tool on.
CODEX_LOCKDOWN = [
    "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check", "--strict-config",
    "-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
    *[a for f in ("shell_tool", "view_image", "multi_agent", "apps", "plugins", "image_generation", "tool_suggest",
                  "hooks", "goals", "memories") for a in ("--disable", f)],
    "-c", "agents.enabled=false", "-c", "tools.update_plan.enabled=false",
    "-c", "tools.experimental_request_user_input.enabled=false", "-c", "project_doc_max_bytes=0",
    "-c", "skills.include_instructions=false", "-c", "skills.bundled.enabled=false",
    "-c", "orchestrator.skills.enabled=false",
]
_CODEX_EFFORT = {"haiku": "low", "sonnet": "medium", "opus": "high"}
_CODEX_LOGIN_MARKERS = ("not logged in", "unauthorized", "401", "please log in", "authentication", "codex login")
# Codex gives MCP servers a filtered environment (HOME, PATH, USER, ...). Windows programs also need these.
_WINDOWS_ENV = ("SYSTEMROOT", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
                "PROGRAMDATA", "TEMP", "TMP", "COMSPEC", "PATHEXT", "HOMEDRIVE", "HOMEPATH")


def codex_bin() -> str:
    path = shutil.which("codex")
    if not path:
        raise LLMError("Codex CLI not found. Install it: npm install -g @openai/codex")
    return path


def codex_version() -> str | None:
    try:
        out = subprocess.run([*cli_command(codex_bin()), "--version"], capture_output=True, text=True,
                             timeout=30).stdout
        return out.split()[-1] if out.strip() else None
    except Exception:
        return None


def _toml(v: Any) -> str:
    """A value for `codex -c key=value` (parsed as TOML)."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{_toml(str(k))} = {_toml(x)}" for k, x in v.items()) + "}"
    return json.dumps(str(v), ensure_ascii=False)


def _codex_model(model: str) -> tuple[str | None, str | None]:
    """(model for -m or None for Codex's default, reasoning effort or None)."""
    from .config import settings

    alias = (model or "sonnet").strip().lower()
    if alias in _CODEX_EFFORT:
        mapped = ((settings().section("llm") or {}).get("codex_models") or {}).get(alias)
        return (str(mapped).strip() or None) if mapped else None, _CODEX_EFFORT[alias]
    return model, None  # already a Codex model name (e.g. apply.model: gpt-5.6-terra)


def _codex_mcp_args(mcp_config: dict | None, allowed_tools: list[str] | None, tool_timeout_s: int) -> list[str]:
    """Claude-style {"mcpServers": {...}} + allowed_tools as `-c mcp_servers.*` overrides."""
    servers = (mcp_config or {}).get("mcpServers") or {}
    only: dict[str, list[str]] = {}
    for a in allowed_tools or []:  # "mcp__server" = every tool of it; "mcp__server__tool" = just that tool
        parts = a.split("__", 2)
        if len(parts) == 3:
            only.setdefault(parts[1], []).append(parts[2])
    extra_env = {k: os.environ[k] for k in _WINDOWS_ENV if os.name == "nt" and k in os.environ}
    args: list[str] = []
    for name, srv in servers.items():
        p = f"mcp_servers.{name}"
        env = {**extra_env, **(srv.get("env") or {})}
        args += ["-c", f"{p}.command={_toml(srv['command'])}", "-c", f"{p}.args={_toml(srv.get('args') or [])}"]
        if env:
            args += ["-c", f"{p}.env={_toml(env)}"]
        if name in only:
            args += ["-c", f"{p}.enabled_tools={_toml(only[name])}"]
        args += ["-c", f"{p}.required=true", "-c", f'{p}.default_tools_approval_mode="approve"',
                 "-c", f'{p}.omit_tools_from=["deferred"]', "-c", f"{p}.startup_timeout_sec=60",
                 "-c", f"{p}.tool_timeout_sec={tool_timeout_s}"]
    return args


def _codex_events(out: str) -> tuple[str | None, dict, list[str], int]:
    """(thread id, token usage, error messages, completed items) from `codex exec --json` output."""
    thread, usage, errors, items = None, {}, [], 0
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = ev.get("type")
        if kind == "thread.started":
            thread = ev.get("thread_id") or thread
        elif kind == "turn.completed":
            usage = ev.get("usage") or usage
        elif kind == "item.completed":
            items += 1
        elif kind in ("turn.failed", "error"):
            err = ev.get("error") if isinstance(ev.get("error"), dict) else {}
            errors.append(str(err.get("message") or ev.get("message") or line)[:1000])
    return thread, usage, errors, items


def _run_codex(
    prompt: str,
    *,
    schema: dict | None = None,
    model: str = "sonnet",
    system: str | None = None,
    tools: list[str] | None = None,
    mcp_config: dict | None = None,
    allowed_tools: list[str] | None = None,
    session_id: str | None = None,
    resume: str | None = None,
    timeout: int = 600,
    cwd: Path | None = None,
    log_name: str | None = None,
    persist: bool = False,
    env_extra: dict[str, str] | None = None,
) -> LLMResult:
    """`run_claude` on Codex. `tools` (built-in tools) must be empty: Codex calls never get a shell or files.
    `session_id` (choosing a new session's id) has no Codex equivalent and is ignored; `resume` works."""
    if tools:
        raise LLMError(f"built-in tools {tools} are not available on the Codex engine")
    tmp = Path(tempfile.mkdtemp(prefix="ap-codex-"))
    workdir = cwd or Path(tempfile.mkdtemp(prefix="ap-run-"))
    last = tmp / "last.txt"
    m, effort = _codex_model(model)
    tool_timeout_s = int(int((env_extra or {}).get("MCP_TOOL_TIMEOUT", "120000")) / 1000)
    args = [*cli_command(codex_bin()), "exec", *(["resume"] if resume else []), *CODEX_LOCKDOWN]
    if m:
        args += ["-m", m]
    if effort:
        args += ["-c", f'model_reasoning_effort="{effort}"']
    args += _codex_mcp_args(mcp_config, allowed_tools, tool_timeout_s)
    if not persist and not resume:
        args.append("--ephemeral")  # one-shot: keep ~/.codex/sessions clean
    if schema:
        (tmp / "schema.json").write_text(json.dumps(schema), encoding="utf-8")
        args += ["--output-schema", str(tmp / "schema.json")]
    args += ["--json", "-o", str(last)]
    args += [resume, "-"] if resume else ["-"]
    full_prompt = f"{system}\n\n---\n\n{prompt}" if system else prompt

    env = dict(os.environ)
    env.update(env_extra or {})
    try:
        proc = subprocess.run(args, input=full_prompt, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, cwd=workdir, env=env)
        text = last.read_text(encoding="utf-8").strip() if last.exists() else ""
    except subprocess.TimeoutExpired as e:
        raise LLMError(f"codex exec timed out after {timeout}s") from e
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if cwd is None:
            shutil.rmtree(workdir, ignore_errors=True)

    thread, usage, errors, items = _codex_events(proc.stdout or "")
    if log_name:
        data_path("logs", "llm", f"{log_name}.json").write_text(json.dumps(
            {"engine": "codex", "thread_id": thread, "usage": usage, "errors": errors, "result": text,
             "stderr": (proc.stderr or "")[-2000:]}, ensure_ascii=False), encoding="utf-8")
    if proc.returncode != 0 or (errors and not text):
        low = " ".join([*errors, proc.stderr or ""]).lower()
        if any(k in low for k in _CODEX_LOGIN_MARKERS):
            raise NotLoggedIn("Codex CLI is not signed in. Run: codex login")
        if any(k in low for k in _LIMIT_MARKERS):
            raise UsageLimited((errors[-1] if errors else proc.stderr[:300]) or "Codex usage limit")
        raise LLMError((errors[-1] if errors else "") or (proc.stderr or "")[-1000:] or f"codex exited {proc.returncode}")

    data: Any = _parse_json_text(text) if schema else None
    return LLMResult(data=data, text=text, session_id=thread or resume, cost_usd=0.0, num_turns=items,
                     raw={"engine": "codex", "usage": usage})
