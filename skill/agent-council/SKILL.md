---
name: agent-council
description: >-
  Convene the other two peer AI coding agents (Antigravity agy, OpenAI Codex,
  and Anthropic Claude Code) in parallel read-only mode for a second opinion,
  then synthesize consensus, dissent, and concrete next steps. Use whenever the
  user asks for a second opinion, peer review, cross-check, or says yes after
  being offered an agent-council review.
---

# Agent Council — Cross-Agent Second Opinion

Use this skill when the user wants an independent review from the **other two** council agents (`agy`, `codex`, `claude`).

## Hard Guardrails

1. **Never recurse**: If your prompt states you are acting as an `agent-council` reviewer or `AGENT_COUNCIL_DEPTH` is set to `1` or higher, STOP immediately — do NOT run `council.py`.
2. **You remain the sole editor**: The peer agents run strictly read-only (`plan` / `read-only`). Never ask them to modify files. Only apply changes yourself after presenting the synthesis and getting the user's go-ahead (unless the user already asked you to auto-fix critical issues).
3. **Pass your exact identity**: Always specify `--self`:
   - Running in **Antigravity (`agy`)** → `--self agy` (invokes `codex` + `claude`)
   - Running in **Codex CLI** → `--self codex` (invokes `agy` + `claude`)
   - Running in **Claude Code** → `--self claude` (invokes `agy` + `codex`)

## Procedure

### 1. Prepare a Focused Review Brief

Write a crisp brief summarizing:
- **Goal**: What the user asked for (2–3 sentences).
- **What changed**: Key files created/modified and core architectural decisions.
- **Open risks / focus**: Any assumptions, edge cases, security boundaries, or trade-offs you want challenged.

### 2. Convene the Council in Parallel

Run the bundled runner script [scripts/council.py](./scripts/council.py) (also installed on PATH as `agent-council`):

```bash
python3 "$(dirname "$0")/scripts/council.py" review ...
```

Prefer invoking `agent-council` directly (or the script path inside this skill directory):

```bash
agent-council review \
  --self <agy|codex|claude> \
  --cwd "<workspace-absolute-path>" \
  --diff \
  --files "<file1>" "<file2>" \
  --focus "<specific risks or questions>" \
  --brief "<concise summary of goal + implementation>"
```

For longer briefs, pipe via stdin with `--prompt -`:

```bash
agent-council review --self <agy|codex|claude> --cwd "<workspace>" --diff --prompt - <<'EOF'
Goal: ...
Approach: ...
Specific questions: ...
EOF
```

Notes:
- Omit `--diff` if the workspace is not a git repository; pass `--files` instead so reviewers know exactly what to inspect.
- Allow up to 3 minutes (`--timeout 180`, default) since both peer CLIs run in parallel.
- If one peer fails or times out, still present the feedback from the peer that succeeded and transparently note the failure.

### 3. Synthesize — Do Not Raw-Dump

Follow [references/synthesis-guide.md](./references/synthesis-guide.md) to deliver a crisp, high-signal report to the user:

1. **Council Consensus** — Findings flagged by **both** reviewers (highest priority).
2. **Divergent / Unique Notes** — Points raised by only one reviewer, tagged with `[codex]`, `[claude]`, or `[agy]`, plus your own honest technical assessment of whether it's valid or a false positive.
3. **Proposed Action Plan** — Numbered, concrete fixes (grouped by Must-fix vs Optional) and ask the user which items they want you to apply.
