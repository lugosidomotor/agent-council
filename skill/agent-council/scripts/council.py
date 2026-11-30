#!/usr/bin/env python3
"""agent-council — Multi-agent second-opinion orchestrator for agy, codex, and claude.

Runs the other two peer CLIs in parallel, strictly read-only, using your local
CLI subscriptions (no API keys required), and outputs structured Markdown or JSON
for the calling agent to synthesize.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

VERSION = "1.0.0"
ALL_AGENTS = ("agy", "codex", "claude")
DEFAULT_TIMEOUT = 180
MAX_DIFF_BYTES = 24_000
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


@dataclass
class AgentResult:
    agent: str
    status: str  # ok | error | timeout | missing | dry_run
    duration_sec: float
    exit_code: int | None
    output: str
    error: str = ""
    command: list[str] | None = None


def load_config() -> dict[str, Any]:
    """Load optional user config from ~/.config/agent-council/config.json."""
    if not CONFIG_PATH.is_file():
        return {}
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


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


def resolve_reviewers(self_agent: str | None, explicit: str | None) -> list[str]:
    if explicit:
        requested = [a.strip().lower() for a in explicit.split(",") if a.strip()]
        invalid = [a for a in requested if a not in ALL_AGENTS]
        if invalid:
            raise ValueError(f"Unknown reviewer(s): {', '.join(invalid)}. Valid: {', '.join(ALL_AGENTS)}")
        return [a for a in requested if a != self_agent]

    if self_agent and self_agent in ALL_AGENTS:
        return [a for a in ALL_AGENTS if a != self_agent]
    return list(ALL_AGENTS)


def collect_git_context(cwd: Path, max_bytes: int = MAX_DIFF_BYTES) -> str:
    """Collect concise git status + diff context if cwd is inside a git repo."""
    try:
        inside = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return ""
    except Exception:
        return ""

    parts: list[str] = []
    for label, cmd in (
        ("Git status", ["git", "status", "--short"]),
        ("Git diff stat", ["git", "diff", "HEAD", "--stat"]),
        ("Git diff", ["git", "diff", "HEAD"]),
    ):
        try:
            proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=10)
            out = proc.stdout.strip()
            if proc.returncode != 0 and "HEAD" in cmd:
                # Repo may have no commits yet; fall back to plain `git diff`
                fallback = [c for c in cmd if c != "HEAD"]
                proc = subprocess.run(fallback, cwd=cwd, capture_output=True, text=True, timeout=10)
                out = proc.stdout.strip()
            if out:
                if label == "Git diff" and len(out.encode("utf-8")) > max_bytes:
                    encoded = out.encode("utf-8")[:max_bytes]
                    out = encoded.decode("utf-8", errors="ignore") + "\n\n[... diff truncated; inspect files directly in workspace ...]"
                parts.append(f"### {label}\n```\n{out}\n```")
        except Exception:
            continue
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


def sanitize_env(extra_depth: int) -> dict[str, str]:
    """Prepare isolated subprocess env with recursion guard and stripped nesting vars."""
    env = os.environ.copy()
    env["AGENT_COUNCIL_DEPTH"] = str(extra_depth)
    # Allow invoking Claude Code cleanly from inside another Claude session or wrapper
    for key in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(key, None)
    return env


def build_agent_invocation(
    agent: str,
    prompt: str,
    cwd: Path,
    timeout: int,
    config: dict[str, Any],
    tmp_dir: Path,
) -> tuple[list[str], str | None, Path | None]:
    """Return (command, stdin_text, output_file_path) for the requested CLI."""
    agent_cfg = config.get("agents", {}).get(agent, {})
    binary = agent_cfg.get("binary") or shutil.which(agent)
    if not binary:
        raise FileNotFoundError(f"CLI binary '{agent}' not found in PATH")

    if agent == "agy":
        cmd = [
            binary,
            "--mode",
            "plan",
            "--sandbox",
            "--disable-slash-commands",
            "--output-format",
            "text",
            "--print-timeout",
            f"{timeout}s",
        ]
        if agent_cfg.get("model"):
            cmd.extend(["--model", str(agent_cfg["model"])])
        if agent_cfg.get("effort"):
            cmd.extend(["--effort", str(agent_cfg["effort"])])
        cmd.extend(["--print", prompt])
        return cmd, None, None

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
        if agent_cfg.get("effort"):
            cmd.extend(["-c", f'model_reasoning_effort="{agent_cfg["effort"]}"'])
        for extra in agent_cfg.get("extra_args", []):
            cmd.append(str(extra))
        cmd.append("-")
        return cmd, prompt, out_file

    if agent == "claude":
        cmd = [
            binary,
            "--print",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--output-format",
            "text",
            "--tools",
            "Read,Grep,Glob",
            "--allowedTools",
            "Read,Grep,Glob",
        ]
        if agent_cfg.get("model"):
            cmd.extend(["--model", str(agent_cfg["model"])])
        if agent_cfg.get("effort"):
            cmd.extend(["--effort", str(agent_cfg["effort"])])
        for extra in agent_cfg.get("extra_args", []):
            cmd.append(str(extra))
        return cmd, prompt, None

    raise ValueError(f"Unsupported agent: {agent}")


def run_single_agent(
    agent: str,
    prompt: str,
    cwd: Path,
    timeout: int,
    config: dict[str, Any],
    next_depth: int,
    dry_run: bool = False,
) -> AgentResult:
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=f"agent-council-{agent}-") as td:
        tmp_dir = Path(td)
        try:
            cmd, stdin_text, out_file = build_agent_invocation(
                agent=agent,
                prompt=prompt,
                cwd=cwd,
                timeout=timeout,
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
            preview_cmd = [("<prompt>" if c == prompt else c) for c in cmd]
            return AgentResult(
                agent=agent,
                status="dry_run",
                duration_sec=0.0,
                exit_code=0,
                output=f"Would execute in {cwd}: {' '.join(preview_cmd)}",
                command=preview_cmd,
            )

        env = sanitize_env(next_depth)
        try:
            proc = subprocess.run(
                cmd,
                input=stdin_text,
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return AgentResult(
                agent=agent,
                status="timeout",
                duration_sec=round(time.monotonic() - start, 2),
                exit_code=None,
                output="",
                error=f"Timed out after {timeout}s",
            )
        except Exception as exc:
            return AgentResult(
                agent=agent,
                status="error",
                duration_sec=round(time.monotonic() - start, 2),
                exit_code=None,
                output="",
                error=str(exc),
            )

        elapsed = round(time.monotonic() - start, 2)
        output_text = ""
        if out_file and out_file.is_file():
            output_text = out_file.read_text(encoding="utf-8", errors="replace").strip()
        if not output_text:
            output_text = (proc.stdout or "").strip()

        stderr_snippet = (proc.stderr or "").strip()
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
        lines.append(f"---")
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
    config = load_config()
    print(f"agent-council v{VERSION} — Environment Doctor\n")

    print("1. Council CLIs:")
    available = 0
    for agent in ALL_AGENTS:
        custom = config.get("agents", {}).get(agent, {}).get("binary")
        path = custom or shutil.which(agent)
        if path:
            available += 1
            print(f"   [OK]   {agent:7s} -> {path}")
        else:
            print(f"   [MISS] {agent:7s} -> not found in PATH")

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

    print(f"\n4. Optional Config: {CONFIG_PATH} ({'found' if CONFIG_PATH.is_file() else 'using defaults'})")
    print(f"\nSummary: {available}/{len(ALL_AGENTS)} council CLIs ready.")
    return 0 if available >= 2 else 1


def cmd_review(args: argparse.Namespace) -> int:
    depth = int(os.environ.get("AGENT_COUNCIL_DEPTH", "0") or "0")
    if depth >= 1 and not args.dry_run:
        sys.stderr.write(
            "agent-council: recursion guard triggered (AGENT_COUNCIL_DEPTH >= 1). "
            "Reviewers must not convene nested councils.\n"
        )
        return 2

    config = load_config()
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

    next_depth = depth + 1
    results: list[AgentResult] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(reviewers)) as pool:
        future_map = {
            pool.submit(
                run_single_agent,
                agent,
                full_prompt,
                cwd,
                timeout,
                config,
                next_depth,
                args.dry_run,
            ): agent
            for agent in reviewers
        }
        # Preserve deterministic reviewer order
        by_agent: dict[str, AgentResult] = {}
        for fut in concurrent.futures.as_completed(future_map):
            res = fut.result()
            by_agent[res.agent] = res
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
    p_rev.add_argument("--diff", action="store_true", help="Attach git status and bounded git diff HEAD")
    p_rev.add_argument("--reviewers", help="Override reviewers as comma-separated list (e.g. codex,claude)")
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
