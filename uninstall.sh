#!/usr/bin/env bash
set -euo pipefail

# agent-council uninstaller
# Surgically removes ONLY symlinks resolving to this agent-council repo and
# validated standalone fenced rule blocks, preserving all other user files.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_SRC="$SCRIPT_DIR/skill/agent-council"
BIN_SRC="$SKILL_SRC/scripts/council.py"

DRY_RUN=0
HAD_ERRORS=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help)
      echo "Usage: ./uninstall.sh [--dry-run]"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

ok()   { printf "  [RM]   %s\n" "$*"; }
warn() { printf "  [WARN] %s\n" "$*" >&2; }
skip() { printf "  [SKIP] %s\n" "$*"; }
dry()  { printf "  [DRY]  %s\n" "$*"; }

remove_owned_symlink() {
  local target="$1"
  local expected="$2"

  if [[ ! -L "$target" ]]; then
    skip "$target (not a symlink)"
    return 0
  fi

  local resolved
  resolved="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$target")"
  local expected_real
  expected_real="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$expected")"

  if [[ "$resolved" != "$expected_real" ]]; then
    skip "$target (points to foreign target: $resolved)"
    return 0
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then
    dry "remove symlink $target -> $resolved"
  else
    rm -f "$target"
    ok "$target"
  fi
}

remove_rule_block() {
  local target="$1"
  if [[ ! -f "$target" ]]; then
    skip "$target (missing)"
    return 0
  fi

  if [[ -L "$target" && ! -e "$target" ]]; then
    warn "$target is a dangling symlink — skipping"
    HAD_ERRORS=1
    return 0
  fi

  if python3 - "$target" "$DRY_RUN" <<'PY'
import os
import re
import sys
import tempfile
from pathlib import Path

target = Path(sys.argv[1])
dry_run = sys.argv[2] == "1"
resolved = target.resolve()
text = resolved.read_bytes().decode("utf-8")

start_matches = list(re.finditer(r"(?m)^<!-- agent-council:start -->\r?$", text))
end_matches = list(re.finditer(r"(?m)^<!-- agent-council:end -->\r?$", text))

if len(start_matches) == 0 and len(end_matches) == 0:
    sys.exit(3)  # nothing to remove

if len(start_matches) != 1 or len(end_matches) != 1:
    sys.stderr.write(
        f"Error: malformed agent-council marker fence in {target} "
        f"(start={len(start_matches)}, end={len(end_matches)}). Refusing to modify file.\n"
    )
    sys.exit(1)

sm, em = start_matches[0], end_matches[0]
if em.start() < sm.end():
    sys.stderr.write(
        f"Error: agent-council end marker precedes start marker in {target}. Refusing to modify file.\n"
    )
    sys.exit(1)

if dry_run:
    sys.exit(0)

before = text[:sm.start()]
after = text[em.end():]

if after.startswith("\r\n"):
    after = after[2:]
elif after.startswith("\n"):
    after = after[1:]

# Remove the single blank separator line inserted before the block
if before.endswith("\r\n\r\n"):
    before = before[:-2]
elif before.endswith("\n\n"):
    before = before[:-1]

updated = before + after
mode = resolved.stat().st_mode
fd, tmp_path = tempfile.mkstemp(dir=str(resolved.parent), prefix=".agent-council-rule-")
try:
    with os.fdopen(fd, "wb") as f:
        f.write(updated.encode("utf-8"))
    os.chmod(tmp_path, mode)
    os.replace(tmp_path, resolved)
except Exception:
    try:
        os.unlink(tmp_path)
    except OSError:
        pass
    raise
PY
  then
    if [[ "$DRY_RUN" -eq 1 ]]; then
      dry "strip fenced agent-council block from $target"
    else
      ok "removed agent-council rule from $target"
    fi
  else
    rc=$?
    if [[ "$rc" -eq 3 ]]; then
      skip "$target (no agent-council rule)"
    else
      warn "skipped $target due to error above"
      HAD_ERRORS=1
    fi
  fi
}

echo ""
echo "agent-council — Uninstaller"
echo ""

echo "1. Removing CLI & skill symlinks:"
remove_owned_symlink "$HOME/.local/bin/agent-council" "$BIN_SRC"

SKILL_TARGETS=(
  "$HOME/.agents/skills/agent-council"
  "$HOME/.claude/skills/agent-council"
  "$HOME/.codex/skills/agent-council"
  "$HOME/.gemini/skills/agent-council"
  "$HOME/.gemini/config/skills/agent-council"
)
for t in "${SKILL_TARGETS[@]}"; do
  remove_owned_symlink "$t" "$SKILL_SRC"
done

echo ""
echo "2. Removing fenced global rules:"
RULE_FILES=(
  "$HOME/.claude/CLAUDE.md"
  "$HOME/.codex/AGENTS.md"
  "$HOME/.gemini/config/GEMINI.md"
  "$HOME/.gemini/GEMINI.md"
)
for rf in "${RULE_FILES[@]}"; do
  remove_rule_block "$rf"
done

echo ""
echo "Done. Optional user config (if any) in ~/.config/agent-council was kept."
exit "$HAD_ERRORS"
