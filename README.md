<p align="center">
  <img src="assets/banner.jpg" alt="agent-council — Multi-agent peer review for agy, codex, and claude" width="100%" />
</p>

<h1 align="center">agent-council</h1>

<p align="center">
  <strong>Peer second opinions across Antigravity (<code>agy</code>), OpenAI Codex (<code>codex</code>), and Claude Code (<code>claude</code>) — powered by your existing CLI subscriptions, zero API keys required.</strong>
</p>

---

## How It Works

Whichever coding CLI you are working in (`agy`, `codex`, or `claude`), after completing a non-trivial task it briefly asks whether you want a second opinion from the other two agents. When you say **yes**, it invokes the shared **`agent-council`** skill, which:

1. Prepares a focused review brief (goal, changed files, optional bounded `git diff`).
2. Launches the **other two CLIs in parallel** in strictly **read-only / plan** mode.
3. Synthesizes both independent reviews into **Consensus** (both flagged it), **Divergent Notes** (only one flagged it + honest evaluation), and a **Concrete Action Plan**.

```mermaid
flowchart LR
    U["You + Active CLI (e.g. agy)"] -->|"Task complete: second opinion?"| D{"Yes"}
    D -->|"agent-council review --self agy"| R["council.py (parallel, read-only)"]
    R --> C1["codex exec --sandbox read-only"]
    R --> C2["claude -p --permission-mode plan"]
    C1 --> S["Active CLI synthesizes Consensus + Dissent"]
    C2 --> S
    S -->|"Actionable fixes"| U
```

## Features

- **Subscription-native**: Invokes your installed `agy`, `codex`, and `claude` CLIs directly — no separate API keys or proxy services.
- **Zero dependencies**: Pure Python 3 standard library (`council.py`) + POSIX Bash installers.
- **Read-only / minimal-side-effect reviewer invocations**:
  - `agy` runs with `--mode plan --sandbox --disable-slash-commands --input-format stream-json --output-format stream-json` (prompt sent over stdin — no `ARG_MAX` limit or `ps` leakage)
  - `codex` runs with `exec --ephemeral --skip-git-repo-check --sandbox read-only -o <tmp> -`
  - `claude` runs with `--print --permission-mode plan --no-session-persistence --strict-mcp-config --disable-slash-commands --settings '{"disableAllHooks":true}' --tools Read,Grep,Glob --allowedTools Read,Grep,Glob`
  - *Note on sandbox limits*: `codex` MCP servers configured in `~/.codex/config.toml` and `agy` workspace permissions are governed by each vendor's CLI sandbox policies; `council.py` enforces plan/read-only flags, disables hooks/MCP where supported, and instructs reviewers never to mutate files.
- **Fail-closed recursion guard**: Only unset or `0` is allowed at top level; child peers always receive `AGENT_COUNCIL_DEPTH=1` and reject nested invocations.
- **Clean process-group timeouts**: Each peer runs in its own session (`start_new_session=True`), so timeouts terminate the entire process group (no orphaned helper processes).
- **Balanced default effort**: Defaults to `--effort high` (override anytime via `--effort low|medium|high|xhigh` or `~/.config/agent-council/config.json`) so reviews stay thorough without stalling in `xhigh` timeouts.
- **No session clutter**: Uses `--ephemeral` (Codex) and `--no-session-persistence` (Claude) so peer reviews stay out of your personal chat history.
- **Resilient partial execution**: If one peer times out or hits a rate limit, the other peer's review is still returned cleanly.
- **Safe idempotent installer**: Installs symlinks and wraps global rule additions in `<!-- agent-council:start --> ... <!-- agent-council:end -->` markers so existing files (like `@RTK.md`) are never overwritten.

## Quick Install

```bash
git clone https://github.com/lugosidomotor/agent-council.git
cd agent-council
./install.sh
```

What `./install.sh` sets up:
- **CLI binary**: `~/.local/bin/agent-council`
- **Cross-CLI skill symlinks**:
  - `~/.agents/skills/agent-council`
  - `~/.claude/skills/agent-council`
  - `~/.codex/skills/agent-council`
  - `~/.gemini/skills/agent-council`
  - `~/.gemini/config/skills/agent-council`
- **Global auto-ask rules** (can be skipped with `./install.sh --no-rules`):
  - `~/.claude/CLAUDE.md`
  - `~/.codex/AGENTS.md`
  - `~/.gemini/config/GEMINI.md`

Preview changes first without touching anything:

```bash
./install.sh --dry-run
```

## Manual CLI Usage

Check your setup at any time:

```bash
agent-council doctor
```

Run a manual second-opinion review from any project directory:

```bash
agent-council review \
  --self agy \
  --cwd /path/to/repo \
  --diff \
  --files src/auth.ts src/session.ts \
  --focus "Check token rotation and race conditions" \
  --brief "Implemented refresh-token rotation with sliding sessions."
```

Useful flags:
- `--self <agy|codex|claude|auto|none>`: Excludes the calling CLI (use `none` to query all 3!).
- `--reviewers codex,claude`: Explicitly pick which peers to query.
- `--prompt <file|->`: Read a longer review brief from a file or stdin.
- `--format json|markdown`: Structured JSON or clean Markdown (default).
- `--timeout 180`: Per-reviewer timeout in seconds.
- `--dry-run`: Print the exact read-only commands without executing them.

## Optional Configuration

Copy `~/.config/agent-council/config.example.json` to `~/.config/agent-council/config.json` to customize default timeouts, models, or reasoning effort per agent:

```json
{
  "timeout_sec": 180,
  "agents": {
    "agy": { "effort": "high" },
    "codex": { "model": "o3" },
    "claude": { "effort": "high" }
  }
}
```

## Project Layout

```text
agent-council/
├── install.sh                         # Idempotent installer (--dry-run, --no-rules)
├── uninstall.sh                       # Surgical uninstaller (--dry-run)
├── config.example.json                # Optional per-agent config template
├── assets/
│   ├── banner.jpg                     # README hero banner (Tribunal)
│   ├── icon.jpg                       # 512x512 square avatar/icon
│   ├── logo-mark.svg                  # Vector square icon mark
│   ├── logo-dark.svg                  # Horizontal dark logo
│   └── logo-light.svg                 # Horizontal light logo
├── rules/
│   └── agent-council-rule.md          # Always-on auto-ask rule snippet
├── skill/agent-council/
│   ├── SKILL.md                       # Shared skill loaded by agy, codex, and claude
│   ├── references/synthesis-guide.md  # Editorial consensus/dissent rubric
│   └── scripts/council.py             # Parallel read-only orchestrator CLI
└── tests/
    └── test_council.py                # Automated test suite
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## Uninstall

```bash
./uninstall.sh
```

Removes only `agent-council` symlinks and the fenced rule blocks — all your other rules and skills stay untouched.

## License

MIT — see [LICENSE](LICENSE).
