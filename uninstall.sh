#!/usr/bin/env bash
set -euo pipefail

# agent-council uninstaller
# Surgically removes agent-council symlinks and fenced rule blocks without
# modifying any other user rules or configurations.

DRY_RUN=0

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
skip() { printf "  [SKIP] %s\n" "$*"; }
dry()  { printf "  [DRY]  %s\n" "$*"; }

remove_symlink() {
  local target="$1"
  if [[ -L "$target" ]]; then
    if [[ "$DRY_RUN" -eq 1 ]]; then
      dry "remove symlink $target"
    else
      rm -f "$target"
      ok "$target"
    fi
  else
    skip "$target (not a symlink)"
  fi
}

remove_rule_block() {
  local target="$1"
  if [[ ! -f "$target" ]]; then
    skip "$target (missing)"
    return 0
  fi

  if ! grep -q "agent-council:start" "$target"; then
    skip "$target (no agent-council rule)"
    return 0
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then
    dry "strip fenced agent-council block from $target"
    return 0
  fi

  python3 - "$target" <<'PY'
import re
import sys
from pathlib import Path

target = Path(sys.argv[1])
text = target.read_text(encoding="utf-8")
pattern = re.compile(
    r"\n*<!-- agent-council:start -->.*?<!-- agent-council:end -->\n*",
    re.S,
)
cleaned = pattern.sub("\n", text).strip()
if cleaned:
    target.write_text(cleaned + "\n", encoding="utf-8")
else:
    target.write_text("", encoding="utf-8")
PY
  ok "removed agent-council rule from $target"
}

echo ""
echo "agent-council — Uninstaller"
echo ""

echo "1. Removing CLI & skill symlinks:"
TARGETS=(
  "$HOME/.local/bin/agent-council"
  "$HOME/.agents/skills/agent-council"
  "$HOME/.claude/skills/agent-council"
  "$HOME/.codex/skills/agent-council"
  "$HOME/.gemini/skills/agent-council"
  "$HOME/.gemini/config/skills/agent-council"
)
for t in "${TARGETS[@]}"; do
  remove_symlink "$t"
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
