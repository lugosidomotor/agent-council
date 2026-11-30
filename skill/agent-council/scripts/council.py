#!/usr/bin/env python3
"""agent-council — Multi-agent second-opinion orchestrator for agy, codex, and claude.

Runs the other two peer CLIs in parallel in read-only / plan mode using your
local CLI subscriptions (no API keys required), and outputs structured Markdown
or JSON for the calling agent to synthesize.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

VERSION = "1.1.0"
ALL_AGENTS = ("agy", "codex", "claude")
VALID_EFFORTS = ("low", "medium", "high", "xhigh")
ALLOWED_TOP_KEYS = frozenset({"timeout_sec", "effort", "agents"})
ALLOWED_AGENT_KEYS = frozenset({"binary", "model", "effort", "extra_args"})
DEFAULT_TIMEOUT = 180
DEFAULT_EFFORT = "high"
MAX_GIT_CONTEXT_BYTES = 24_000
CONFIG_PATH = Path.home() / ".config" / "agent-council" / "config.json"

REVIEWER_SYSTEM_PREAMBLE = """\
You are serving as an independent peer reviewer on the agent-council.
Rules you MUST follow:
1. READ-ONLY REVIEW: Do NOT edit, write, or delete any files and do NOT run mutating shell commands.
2. NO RECURSION: Do NOT invoke agent-council, agy, codex, or claude.
3. BE SPECIFIC & HONEST: Cite exact file paths, line numbers, edge cases, regressions, security issues, or simpler designs. Skip praise and filler.
4. FORMAT YOUR RESPONSE CONCISELY WITH THESE SECTIONS:
   - Verdict: (Approve / Approve with minor notes / Request changes)
   - Critical Issues (bugs, security, broken edge cases — or "None")
   - Improvements & Trade-offs (architecture, clarity, maintainability)
   - What looks solid (1–2 bullets max)
"""

_ACTIVE_PGIDS_LOCK = threading.Lock()
_ACTIVE_PGIDS: set[int] = set()


class ConfigError(ValueError):
    """Raised when ~/.config/agent-council/config.json is malformed."""


@dataclass
class AgentResult:
    agent: str
    status: str  # ok | error | timeout | missing | dry_run
    duration_sec: float
    exit_code: int | None
    output: str
    error: str = ""
    command: list[str] | None = None


def load_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load and strictly validate optional user config."""
    if not path.is_file():
        return {}
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Failed to read {path}: {exc}") from exc

    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"Config root in {path} must be a JSON object.")

    unknown_top = set(raw.keys()) - ALLOWED_TOP_KEYS
    if unknown_top:
        raise ConfigError(
            f"Unknown config key(s) in {path}: {', '.join(sorted(unknown_top))}. "
            f"Allowed: {', '.join(sorted(ALLOWED_TOP_KEYS))}"
        )

    if "timeout_sec" in raw:
        t = raw["timeout_sec"]
        if isinstance(t, bool) or not isinstance(t, int) or t <= 0:
            raise ConfigError(f"'timeout_sec' in {path} must be a positive integer.")

    if "effort" in raw:
        eff = raw["effort"]
        if eff is not None and eff not in VALID_EFFORTS:
            raise ConfigError(f"'effort' in {path} must be one of {', '.join(VALID_EFFORTS)}.")

    if "agents" in raw:
        agents = raw["agents"]
        if not isinstance(agents, dict):
            raise ConfigError(f"'agents' in {path} must be a JSON object, got {type(agents).__name__}.")
        for name, cfg in agents.items():
            if name not in ALL_AGENTS:
                raise ConfigError(f"Unknown agent '{name}' in {path}. Valid: {', '.join(ALL_AGENTS)}")
            if not isinstance(cfg, dict):
                raise ConfigError(f"'agents.{name}' in {path} must be a JSON object, got {type(cfg).__name__}.")
            unknown_keys = set(cfg.keys()) - ALLOWED_AGENT_KEYS
            if unknown_keys:
                raise ConfigError(f"Unknown key(s) in 'agents.{name}': {', '.join(sorted(unknown_keys))}")
            if "binary" in cfg and (not isinstance(cfg["binary"], str) or not cfg["binary"].strip()):
                raise ConfigError(f"'agents.{name}.binary' in {path} must be a non-empty string.")
            if "model" in cfg and cfg["model"] is not None and not isinstance(cfg["model"], str):
                raise ConfigError(f"'agents.{name}.model' in {path} must be a string.")
            if "effort" in cfg and cfg["effort"] is not None and cfg["effort"] not in VALID_EFFORTS:
                raise ConfigError(
                    f"'agents.{name}.effort' in {path} must be one of {', '.join(VALID_EFFORTS)}."
                )
            if "extra_args" in cfg:
                ea = cfg["extra_args"]
                if not isinstance(ea, list) or not all(isinstance(x, str) for x in ea):
                    raise ConfigError(f"'agents.{name}.extra_args' in {path} must be a list of strings.")

    return raw


def check_recursion_guard() -> None:
    """Fail-closed recursion guard: ONLY unset or literal '0' is permitted."""
    raw = os.environ.get("AGENT_COUNCIL_DEPTH")
    if raw is None or raw == "0":
        return
    raise PermissionError(
        f"Recursion guard triggered (AGENT_COUNCIL_DEPTH={raw!r}). "
        "Reviewers must not convene nested councils."
    )


def detect_self_agent() -> str | None:
    """Best-effort detection of which CLI invoked agent-council."""
    env = os.environ
    if any(k.startswith("CLAUDE") for k in env):
        return "claude"
    if any(k.startswith("CODEX") for k in env):
        return "codex"
    if any(k.startswith(("ANTIGRAVITY", "AGY_")) for k in env):
        return "agy"
    return None


def resolve_binary(agent: str, config: dict[str, Any]) -> str | None:
    """Resolve an agent executable from config (with ~ expansion) or PATH."""
    custom = config.get("agents", {}).get(agent, {}).get("binary")
    if custom:
        expanded = str(Path(custom).expanduser())
        if os.path.sep in expanded:
            return expanded if (os.path.isfile(expanded) and os.access(expanded, os.X_OK)) else None
        return shutil.which(expanded)
    return shutil.which(agent)


def resolve_reviewers(self_agent: str | None, explicit: str | None) -> list[str]:
    if explicit:
        requested = [a.strip().lower() for a in explicit.split(",") if a.strip()]
        invalid = [a for a in requested if a not in ALL_AGENTS]
        if invalid:
            raise ValueError(f"Unknown reviewer(s): {', '.join(invalid)}. Valid: {', '.join(ALL_AGENTS)}")
        seen: set[str] = set()
        result: list[str] = []
        for a in requested:
            if a != self_agent and a not in seen:
                seen.add(a)
                result.append(a)
        return result

    if self_agent and self_agent in ALL_AGENTS:
        return [a for a in ALL_AGENTS if a != self_agent]
    return list(ALL_AGENTS)


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_process_group(pgid: int, proc: subprocess.Popen[Any] | None = None, grace_sec: float = 1.5) -> None:
    """Terminate an entire process group cleanly, including helpers that ignore SIGTERM."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        if proc is not None:
            try:
                proc.wait(timeout=0.5)
            except Exception:
                pass
        return
    except Exception:
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
        if not _pgid_alive(pgid):
            return
        time.sleep(0.05)

    if _pgid_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass

    if proc is not None:
        try:
            proc.wait(timeout=2.0)
        except Exception:
            pass


def _terminate_all_active_pgids() -> None:
    with _ACTIVE_PGIDS_LOCK:
        pgids = list(_ACTIVE_PGIDS)
    for pgid in pgids:
        terminate_process_group(pgid, None, grace_sec=0.5)


def run_bounded_git(cmd: list[str], cwd: Path, max_bytes: int, timeout: float = 10.0) -> tuple[int, str, bool]:
    """Run a read-only git command with non-blocking deadline enforcement and byte cap."""
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return 127, "", False

    pgid = proc.pid
    chunks: list[bytes] = []
    total = 0
    truncated = False
    timed_out = False
    deadline = time.monotonic() + timeout

    try:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                terminate_process_group(pgid, proc)
                break
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                timed_out = True
                terminate_process_group(pgid, proc)
                break
            to_read = min(4096, max_bytes - total + 1)
            data = os.read(fd, to_read)
            if not data:
                break
            if total + len(data) > max_bytes:
                chunks.append(data[: max_bytes - total])
                total = max_bytes
                truncated = True
                terminate_process_group(pgid, proc)
                break
            chunks.append(data)
            total += len(data)
        if not truncated and not timed_out:
            rem = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=rem)
            except subprocess.TimeoutExpired:
                timed_out = True
                terminate_process_group(pgid, proc)
    except Exception:
        terminate_process_group(pgid, proc)
        return 1, "", False
    finally:
        if proc.stdout:
            proc.stdout.close()

    if timed_out:
        return 124, "", False
    text = b"".join(chunks).decode("utf-8", errors="replace").strip()
    return (0 if truncated else (proc.returncode or 0)), text, truncated


def collect_git_context(cwd: Path, max_bytes: int = MAX_GIT_CONTEXT_BYTES) -> str:
    """Collect read-only git status + diff context under a shared streaming byte budget."""
    git_base = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false"]
    rc, out, _ = run_bounded_git(
        [*git_base, "rev-parse", "--is-inside-work-tree"],
        cwd=cwd,
        max_bytes=64,
        timeout=5.0,
    )
    if rc != 0 or out != "true":
        return ""

    head_rc, _, _ = run_bounded_git(
        [*git_base, "rev-parse", "--verify", "HEAD"],
        cwd=cwd,
        max_bytes=128,
        timeout=5.0,
    )
    diff_target = ["HEAD"] if head_rc == 0 else []

    remaining = max_bytes
    parts: list[str] = []
    specs = (
        ("Git status", [*git_base, "status", "--short"], min(4096, remaining)),
        (
            "Git diff stat",
            [*git_base, "diff", "--no-ext-diff", "--no-textconv", *diff_target, "--stat"],
            min(4096, remaining),
        ),
        (
            "Git diff",
            [*git_base, "diff", "--no-ext-diff", "--no-textconv", *diff_target],
            remaining,
        ),
    )

    for label, cmd, cap in specs:
        if remaining <= 0:
            break
        budget = min(cap, remaining)
        rc, text, truncated = run_bounded_git(cmd, cwd=cwd, max_bytes=budget, timeout=10.0)
        if rc == 0 and text:
            remaining -= len(text.encode("utf-8"))
            if truncated:
                text += "\n\n[... output truncated to stay within context budget; inspect files directly in workspace ...]"
            parts.append(f"### {label}\n```\n{text}\n```")

    return "\n\n".join(parts)


def build_prompt(
    brief: str,
    cwd: Path,
    focus: str | None,
    files: list[str],
    include_diff: bool,
) -> str:
    sections = [REVIEWER_SYSTEM_PREAMBLE.strip(), f"## Workspace\n`{cwd}`"]

    if brief.strip():
        sections.append(f"## Task & Solution Brief\n{brief.strip()}")

    if focus and focus.strip():
        sections.append(f"## Specific Questions / Focus Areas\n{focus.strip()}")

    if files:
        file_list = "\n".join(f"- `{f}`" for f in files)
        sections.append(f"## Relevant Files to Inspect\n{file_list}")

    if include_diff:
        diff_ctx = collect_git_context(cwd)
        if diff_ctx:
            sections.append(f"## Repository Changes\n{diff_ctx}")

    return "\n\n".join(sections) + "\n"


def sanitize_env() -> dict[str, str]:
    """Prepare isolated subprocess env with fail-closed recursion depth=1."""
    env = os.environ.copy()
    env["AGENT_COUNCIL_DEPTH"] = "1"
    for key in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(key, None)
    return env


def parse_agy_stream_output(raw_stdout: str) -> str:
    """Extract final response text from agy --output-format stream-json NDJSON output."""
    if not raw_stdout.strip():
        return ""
    deltas: list[str] = []
    final_response: str | None = None
    parsed_any = False

    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        parsed_any = True
        ev = obj.get("event")
        if ev == "result" and isinstance(obj.get("result"), dict):
            resp = obj["result"].get("response")
            if isinstance(resp, str) and resp.strip():
                final_response = resp.strip()
        elif ev == "step_update" and isinstance(obj.get("step_update"), dict):
            su = obj["step_update"]
            if su.get("step_type") == "agent_response" and isinstance(su.get("text_delta"), str):
                deltas.append(su["text_delta"])

    if final_response is not None:
        return final_response
    if deltas:
        return "".join(deltas).strip()
    if not parsed_any:
        return raw_stdout.strip()
    return ""


def build_agent_invocation(
    agent: str,
    prompt: str,
    cwd: Path,
    timeout: int,
    effort: str | None,
    config: dict[str, Any],
    tmp_dir: Path,
) -> tuple[list[str], str, Path | None]:
    """Return (command, stdin_text, output_file_path) for the requested CLI."""
    agent_cfg = config.get("agents", {}).get(agent, {})
    binary = resolve_binary(agent, config)
    if not binary:
        raise FileNotFoundError(f"CLI binary '{agent}' not found or not executable")

    effective_effort = effort or agent_cfg.get("effort") or config.get("effort") or DEFAULT_EFFORT
    inner_timeout = max(5, timeout - 5) if timeout > 10 else timeout

    if agent == "agy":
        cmd = [
            binary,
            "--mode",
            "plan",
            "--sandbox",
            "--disable-slash-commands",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--print-timeout",
            f"{inner_timeout}s",
        ]
        if agent_cfg.get("model"):
            cmd.extend(["--model", str(agent_cfg["model"])])
        if effective_effort:
            cmd.extend(["--effort", str(effective_effort)])
        for extra in agent_cfg.get("extra_args", []):
            cmd.append(str(extra))
        ndjson_prompt = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        return cmd, ndjson_prompt, None

    if agent == "codex":
        out_file = tmp_dir / "codex_last_message.md"
        cmd = [
            binary,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "-C",
            str(cwd),
            "-o",
            str(out_file),
        ]
        if agent_cfg.get("model"):
            cmd.extend(["-m", str(agent_cfg["model"])])
        if effective_effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effective_effort}"'])
        for extra in agent_cfg.get("extra_args", []):
            cmd.append(str(extra))
        cmd.append("-")
        return cmd, prompt, out_file

    if agent == "claude":
        cmd = [
            binary,
            "--print",
            "--permission-mode",
            "plan",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--settings",
            '{"disableAllHooks":true}',
            "--output-format",
            "text",
            "--tools",
            "Read,Grep,Glob",
            "--allowedTools",
            "Read,Grep,Glob",
        ]
        if agent_cfg.get("model"):
            cmd.extend(["--model", str(agent_cfg["model"])])
        if effective_effort:
            cmd.extend(["--effort", str(effective_effort)])
        for extra in agent_cfg.get("extra_args", []):
            cmd.append(str(extra))
        return cmd, prompt, None

    raise ValueError(f"Unsupported agent: {agent}")


def run_single_agent(
    agent: str,
    prompt: str,
    cwd: Path,
    timeout: int,
    effort: str | None,
    config: dict[str, Any],
    dry_run: bool = False,
) -> AgentResult:
    start = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix=f"agent-council-{agent}-") as td:
            tmp_dir = Path(td)
            try:
                cmd, stdin_text, out_file = build_agent_invocation(
                    agent=agent,
                    prompt=prompt,
                    cwd=cwd,
                    timeout=timeout,
                    effort=effort,
                    config=config,
                    tmp_dir=tmp_dir,
                )
            except FileNotFoundError as exc:
                return AgentResult(
                    agent=agent,
                    status="missing",
                    duration_sec=round(time.monotonic() - start, 2),
                    exit_code=None,
                    output="",
                    error=str(exc),
                )

            if dry_run:
                return AgentResult(
                    agent=agent,
                    status="dry_run",
                    duration_sec=0.0,
                    exit_code=0,
                    output=f"Would execute in {cwd} (prompt via stdin): {' '.join(cmd)}",
                    command=cmd,
                )

            env = sanitize_env()
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
            pgid = proc.pid
            with _ACTIVE_PGIDS_LOCK:
                _ACTIVE_PGIDS.add(pgid)

            try:
                stdout_raw, stderr_raw = proc.communicate(input=stdin_text, timeout=timeout)
            except subprocess.TimeoutExpired:
                terminate_process_group(pgid, proc)
                try:
                    proc.communicate(timeout=1.0)
                except Exception:
                    pass
                return AgentResult(
                    agent=agent,
                    status="timeout",
                    duration_sec=round(time.monotonic() - start, 2),
                    exit_code=None,
                    output="",
                    error=f"Timed out after {timeout}s (process group terminated)",
                )
            except BaseException:
                terminate_process_group(pgid, proc)
                raise
            finally:
                # Reap any lingering helpers even if the leader already exited
                if _pgid_alive(pgid):
                    terminate_process_group(pgid, proc, grace_sec=0.5)
                with _ACTIVE_PGIDS_LOCK:
                    _ACTIVE_PGIDS.discard(pgid)

            elapsed = round(time.monotonic() - start, 2)
            output_text = ""
            if out_file and out_file.is_file():
                output_text = out_file.read_text(encoding="utf-8", errors="replace").strip()
            if not output_text:
                if agent == "agy":
                    output_text = parse_agy_stream_output(stdout_raw or "")
                else:
                    output_text = (stdout_raw or "").strip()

            stderr_snippet = (stderr_raw or "").strip()
            if len(stderr_snippet) > 1200:
                stderr_snippet = stderr_snippet[-1200:]

            if proc.returncode == 0 and output_text:
                return AgentResult(
                    agent=agent,
                    status="ok",
                    duration_sec=elapsed,
                    exit_code=0,
                    output=output_text,
                )

            return AgentResult(
                agent=agent,
                status="error",
                duration_sec=elapsed,
                exit_code=proc.returncode,
                output=output_text,
                error=stderr_snippet or f"Exited with code {proc.returncode} and empty output",
            )
    except Exception as exc:
        return AgentResult(
            agent=agent,
            status="error",
            duration_sec=round(time.monotonic() - start, 2),
            exit_code=None,
            output="",
            error=f"Unexpected reviewer error: {exc}",
        )


def format_markdown_report(
    self_agent: str | None,
    cwd: Path,
    results: list[AgentResult],
) -> str:
    lines = [
        "# Agent Council — Peer Feedback Report",
        "",
        f"- **Caller**: `{self_agent or 'unspecified'}`",
        f"- **Workspace**: `{cwd}`",
        f"- **Reviewers**: {', '.join(f'`{r.agent}` ({r.status}, {r.duration_sec}s)' for r in results)}",
        "",
    ]
    for res in results:
        lines.append("---")
        lines.append(f"## Reviewer: `{res.agent}` (`{res.status}` · {res.duration_sec}s)")
        lines.append("")
        if res.output:
            lines.append(res.output)
            lines.append("")
        if res.error:
            lines.append(f"> **Error**: {res.error}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def cmd_doctor(args: argparse.Namespace) -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        sys.stderr.write(f"agent-council: {exc}\n")
        return 1

    print(f"agent-council v{VERSION} — Environment Doctor\n")

    print("1. Council CLIs:")
    available = 0
    for agent in ALL_AGENTS:
        path = resolve_binary(agent, config)
        if path:
            available += 1
            print(f"   [OK]   {agent:7s} -> {path}")
        else:
            print(f"   [MISS] {agent:7s} -> not found or not executable")

    print("\n2. Skill Installations:")
    skill_paths = [
        Path.home() / ".agents" / "skills" / "agent-council" / "SKILL.md",
        Path.home() / ".claude" / "skills" / "agent-council" / "SKILL.md",
        Path.home() / ".codex" / "skills" / "agent-council" / "SKILL.md",
        Path.home() / ".gemini" / "skills" / "agent-council" / "SKILL.md",
        Path.home() / ".gemini" / "config" / "skills" / "agent-council" / "SKILL.md",
    ]
    for sp in skill_paths:
        mark = "[OK]  " if sp.is_file() else "[--]  "
        print(f"   {mark} {sp}")

    print("\n3. Global Auto-Ask Rules:")
    rule_files = [
        Path.home() / ".claude" / "CLAUDE.md",
        Path.home() / ".codex" / "AGENTS.md",
        Path.home() / ".gemini" / "config" / "GEMINI.md",
    ]
    for rf in rule_files:
        if rf.is_file() and "agent-council:start" in rf.read_text(encoding="utf-8", errors="ignore"):
            print(f"   [OK]   {rf}")
        else:
            print(f"   [--]   {rf} (rule not installed)")

    print(f"\n4. Optional Config: {CONFIG_PATH} ({'valid' if CONFIG_PATH.is_file() else 'using defaults'})")
    print(f"\nSummary: {available}/{len(ALL_AGENTS)} council CLIs ready.")
    return 0 if available >= 2 else 1


def cmd_review(args: argparse.Namespace) -> int:
    if not args.dry_run:
        try:
            check_recursion_guard()
        except PermissionError as exc:
            sys.stderr.write(f"agent-council: {exc}\n")
            return 2

    try:
        config = load_config()
    except ConfigError as exc:
        sys.stderr.write(f"agent-council: {exc}\n")
        return 1

    if args.timeout is not None and args.timeout <= 0:
        sys.stderr.write("agent-council: --timeout must be a positive integer.\n")
        return 1

    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        sys.stderr.write(f"agent-council: workspace directory does not exist: {cwd}\n")
        return 1

    self_agent: str | None = args.self_agent
    if self_agent == "auto":
        self_agent = detect_self_agent()
    elif self_agent == "none":
        self_agent = None

    try:
        reviewers = resolve_reviewers(self_agent, args.reviewers)
    except ValueError as exc:
        sys.stderr.write(f"agent-council: {exc}\n")
        return 1

    if not reviewers:
        sys.stderr.write("agent-council: no reviewers selected.\n")
        return 1

    brief = ""
    if args.prompt == "-":
        brief = sys.stdin.read()
    elif args.prompt:
        p = Path(args.prompt).expanduser()
        brief = p.read_text(encoding="utf-8") if p.is_file() else args.prompt
    elif args.brief:
        brief = args.brief
    elif not sys.stdin.isatty():
        brief = sys.stdin.read()

    if not brief.strip() and not args.diff and not args.files:
        sys.stderr.write(
            "agent-council: provide --brief, --prompt <file|->, --files, or --diff.\n"
        )
        return 1

    timeout = args.timeout or int(config.get("timeout_sec", DEFAULT_TIMEOUT))
    full_prompt = build_prompt(
        brief=brief,
        cwd=cwd,
        focus=args.focus,
        files=args.files or [],
        include_diff=args.diff,
    )

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    interrupted = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        interrupted.set()
        _terminate_all_active_pgids()
        raise KeyboardInterrupt()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    by_agent: dict[str, AgentResult] = {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(reviewers))
    try:
        future_map = {
            pool.submit(
                run_single_agent,
                agent,
                full_prompt,
                cwd,
                timeout,
                args.effort,
                config,
                args.dry_run,
            ): agent
            for agent in reviewers
        }
        for fut in concurrent.futures.as_completed(future_map):
            agent_name = future_map[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = AgentResult(
                    agent=agent_name,
                    status="error",
                    duration_sec=0.0,
                    exit_code=None,
                    output="",
                    error=f"Worker crashed: {exc}",
                )
            by_agent[agent_name] = res
    except KeyboardInterrupt:
        _terminate_all_active_pgids()
        pool.shutdown(wait=False, cancel_futures=True)
        sys.stderr.write("agent-council: interrupted — terminated all active reviewers.\n")
        return 130
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        if not interrupted.is_set():
            pool.shutdown(wait=True)

    results = [by_agent[a] for a in reviewers]

    if args.format == "json":
        payload = {
            "version": VERSION,
            "self": self_agent,
            "cwd": str(cwd),
            "results": [asdict(r) for r in results],
        }
        rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    else:
        rendered = format_markdown_report(self_agent, cwd, results)

    if args.out:
        out_path = Path(args.out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")

    sys.stdout.write(rendered)

    any_ok = any(r.status in ("ok", "dry_run") for r in results)
    return 0 if any_ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-council",
        description="Convene peer AI coding CLIs (agy, codex, claude) for parallel read-only second opinions.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_doc = sub.add_parser("doctor", help="Verify installed CLIs, skill symlinks, and global rules")
    p_doc.set_defaults(func=cmd_doctor)

    p_ver = sub.add_parser("version", help="Print agent-council version")
    p_ver.set_defaults(func=lambda _: (print(f"agent-council {VERSION}"), 0)[1])

    p_rev = sub.add_parser("review", help="Request parallel peer review from the other council agents")
    p_rev.add_argument(
        "--self",
        dest="self_agent",
        choices=["agy", "codex", "claude", "auto", "none"],
        default="auto",
        help="The calling CLI (excluded from reviewers). Default: auto",
    )
    p_rev.add_argument("--cwd", default=".", help="Workspace directory to review (default: current directory)")
    p_rev.add_argument("--brief", help="Inline summary of the task and what was built/changed")
    p_rev.add_argument("--prompt", help="Path to a brief markdown file, or '-' to read from stdin")
    p_rev.add_argument("--focus", help="Specific questions or risk areas for reviewers to focus on")
    p_rev.add_argument("--files", nargs="*", help="Relevant file paths (relative to --cwd)")
    p_rev.add_argument("--diff", action="store_true", help="Attach bounded read-only git status and diff")
    p_rev.add_argument("--reviewers", help="Override reviewers as comma-separated list (e.g. codex,claude)")
    p_rev.add_argument(
        "--effort",
        choices=list(VALID_EFFORTS),
        default=None,
        help=f"Reasoning effort override for reviewers (default: {DEFAULT_EFFORT})",
    )
    p_rev.add_argument("--timeout", type=int, default=None, help=f"Per-reviewer timeout in seconds (default: {DEFAULT_TIMEOUT})")
    p_rev.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format")
    p_rev.add_argument("--out", help="Optional path to also save the raw report")
    p_rev.add_argument("--dry-run", action="store_true", help="Print commands without executing CLIs")
    p_rev.set_defaults(func=cmd_review)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
