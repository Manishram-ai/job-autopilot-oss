"""Headless Claude Code calls (`claude -p`) on your subscription. No API key.

Every call runs in an empty scratch directory with user/project settings ignored, so nothing from
this repo's CLAUDE.md or your personal Claude Code config leaks into job-application prompts.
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


class LLMError(RuntimeError):
    pass


class UsageLimited(LLMError):
    """Claude Code subscription limit or rate limit. Back off and retry later."""


class NotLoggedIn(LLMError):
    pass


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
    """Run one headless Claude Code turn and return its (structured) result.

    tools=None or [] disables every built-in tool (pure text/JSON generation).
    mcp_config + allowed_tools give the agent exactly those MCP tools and nothing else.
    """
    args = [claude_bin(), "-p", "--model", model, "--output-format", "json",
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
    try:
        out = subprocess.run([claude_bin(), "auth", "status"], capture_output=True, text=True, timeout=30).stdout
        return bool(json.loads(out).get("loggedIn"))
    except Exception:
        return False
