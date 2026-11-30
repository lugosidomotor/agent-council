#!/usr/bin/env bash
set -euo pipefail

# agent-council installer
# Idempotently installs the skill, CLI binary, and global auto-ask rules
# across Antigravity (agy), Codex CLI, and Claude Code.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_SRC="$SCRIPT_DIR/skill/agent-council"
BIN_SRC="$SKILL_SRC/scripts/council.py"
RULE_SRC="$SCRIPT_DIR/rules/agent-council-rule.md"
CONFIG_EXAMPLE_SRC="$SCRIPT_DIR/config.example.json"

DRY_RUN=0
INSTALL_RULES=1

usage() {
  cat <<EOF
Usage: ./install.sh [OPTIONS]

Options:
  --no-rules   Install only the skill and CLI binary (skip global auto-ask rules)
  --dry-run    Show what would be installed without modifying files
  -h, --help   Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-rules) INSTALL_RULES=0; shift ;;
    --dry-run)  DRY_RUN=1; shift ;;
    -h|--help)  usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

log()  { printf "  %s\n" "$*"; }
ok()   { printf "  [OK]   %s\n" "$*"; }
skip() { printf "  [SKIP] %s\n" "$*"; }
dry()  { printf "  [DRY]  %s\n" "$*"; }

link_item() {
  local src="$1"
  local dst="$2"
  local parent
  parent="$(dirname "$dst")"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    dry "symlink $dst -> $src"
    return 0
  fi

  mkdir -p "$parent"
  if [[ -L "$dst" ]]; then
    rm -f "$dst"
  elif [[ -e "$dst" ]]; then
    local backup="${dst}.bak.$(date +%Y%m%d%H%M%S)"
    mv "$dst" "$backup"
    log "Backed up existing path to $backup"
  fi
  ln -s "$src" "$dst"
  ok "$dst -> $src"
}

upsert_rule_block() {
  local target="$1"
  local rule_file="$2"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    dry "upsert fenced agent-council rule into $target"
    return 0
  fi

  mkdir -p "$(dirname "$target")"
  python3 - "$target" "$rule_file" <<'PY'
import re
import sys
from pathlib import Path

target = Path(sys.argv[1])
rule_body = Path(sys.argv[2]).read_text(encoding="utf-8").strip()
start = "<!-- agent-council:start -->"
end = "<!-- agent-council:end -->"
block = f"{start}\n{rule_body}\n{end}\n"

existing = target.read_text(encoding="utf-8") if target.is_file() else ""
pattern = re.compile(re.escape(start) + r".*?" + re.escape(end) + r"\n?", re.S)

if pattern.search(existing):
    updated = pattern.sub(block, existing, count=1)
else:
    sep = "\n\n" if existing.strip() else ""
    updated = existing.rstrip() + sep + block

target.write_text(updated, encoding="utf-8")
PY
  ok "rule synced in $target"
}

echo ""
echo "agent-council — Installer"
echo "Source: $SCRIPT_DIR"
echo ""

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required." >&2
  exit 1
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  chmod +x "$BIN_SRC"
fi

echo "1. Installing CLI binary:"
link_item "$BIN_SRC" "$HOME/.local/bin/agent-council"

echo ""
echo "2. Installing cross-CLI skill symlinks:"
SKILL_TARGETS=(
  "$HOME/.agents/skills/agent-council"
  "$HOME/.claude/skills/agent-council"
  "$HOME/.codex/skills/agent-council"
  "$HOME/.gemini/skills/agent-council"
  "$HOME/.gemini/config/skills/agent-council"
)
for dst in "${SKILL_TARGETS[@]}"; do
  link_item "$SKILL_SRC" "$dst"
done

echo ""
echo "3. Global auto-ask rules:"
if [[ "$INSTALL_RULES" -eq 1 ]]; then
  RULE_TARGETS=(
    "$HOME/.claude/CLAUDE.md"
    "$HOME/.codex/AGENTS.md"
    "$HOME/.gemini/config/GEMINI.md"
  )
  # Also update ~/.gemini/GEMINI.md if the user already maintains one
  if [[ -f "$HOME/.gemini/GEMINI.md" ]]; then
    RULE_TARGETS+=("$HOME/.gemini/GEMINI.md")
  fi
  for rf in "${RULE_TARGETS[@]}"; do
    upsert_rule_block "$rf" "$RULE_SRC"
  done
else
  skip "Global rules skipped (--no-rules). Invoke via the agent-council skill manually."
fi

echo ""
echo "4. Optional config directory:"
CFG_DIR="$HOME/.config/agent-council"
if [[ "$DRY_RUN" -eq 1 ]]; then
  dry "copy $CONFIG_EXAMPLE_SRC -> $CFG_DIR/config.example.json"
else
  mkdir -p "$CFG_DIR"
  cp "$CONFIG_EXAMPLE_SRC" "$CFG_DIR/config.example.json"
  ok "$CFG_DIR/config.example.json"
fi

echo ""
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  echo "Note: $HOME/.local/bin is not in your current PATH."
  echo "      Add this to ~/.zshrc: export PATH=\"\$HOME/.local/bin:\$PATH\""
  echo ""
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  echo "5. Running environment check:"
  echo ""
  python3 "$BIN_SRC" doctor || true
else
  echo "Dry run complete — no changes were written."
fi
