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
BACKUP_DIR="$HOME/.config/agent-council/backups"

DRY_RUN=0
INSTALL_RULES=1
HAD_ERRORS=0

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
warn() { printf "  [WARN] %s\n" "$*" >&2; }
skip() { printf "  [SKIP] %s\n" "$*"; }
dry()  { printf "  [DRY]  %s\n" "$*"; }

link_item() {
  local src="$1"
  local dst="$2"
  local parent
  parent="$(dirname "$dst")"

  if [[ -L "$dst" ]]; then
    local current_target
    current_target="$(readlink "$dst")"
    if [[ "$current_target" == "$src" ]]; then
      if [[ "$DRY_RUN" -eq 1 ]]; then
        dry "already linked $dst -> $src"
      else
        ok "$dst -> $src (unchanged)"
      fi
      return 0
    fi
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then
    if [[ -L "$dst" || -e "$dst" ]]; then
      dry "backup existing $dst into $BACKUP_DIR and symlink -> $src"
    else
      dry "symlink $dst -> $src"
    fi
    return 0
  fi

  mkdir -p "$parent"
  if [[ -L "$dst" || -e "$dst" ]]; then
    mkdir -p "$BACKUP_DIR"
    local safe_name
    safe_name="$(basename "$parent")_$(basename "$dst").$(date +%Y%m%d%H%M%S)"
    local backup="$BACKUP_DIR/$safe_name"
    mv "$dst" "$backup"
    log "Moved existing path to $backup (outside skills scan dir)"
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
  if python3 - "$target" "$rule_file" <<'PY'
import os
import re
import sys
import tempfile
from pathlib import Path

target = Path(sys.argv[1])
rule_body = Path(sys.argv[2]).read_text(encoding="utf-8").strip()
START = "<!-- agent-council:start -->"
END = "<!-- agent-council:end -->"
block = f"{START}\n{rule_body}\n{END}\n"

# Never write through a dangling symlink; resolve valid symlink target cleanly
if target.is_symlink() and not target.exists():
    sys.stderr.write(f"Error: {target} is a dangling symlink. Refusing to create target.\n")
    sys.exit(1)

resolved = target.resolve() if target.exists() else target
existing = resolved.read_bytes().decode("utf-8") if resolved.is_file() else ""

# Match ONLY standalone fence lines so inline prose mentioning markers is rejected/safe
start_matches = list(re.finditer(r"(?m)^<!-- agent-council:start -->\r?$", existing))
end_matches = list(re.finditer(r"(?m)^<!-- agent-council:end -->\r?$", existing))

if len(start_matches) != len(end_matches) or len(start_matches) > 1:
    sys.stderr.write(
        f"Error: malformed agent-council marker fence in {target} "
        f"(start={len(start_matches)}, end={len(end_matches)}). Refusing to modify file.\n"
    )
    sys.exit(1)

if len(start_matches) == 1:
    sm, em = start_matches[0], end_matches[0]
    if em.start() < sm.end():
        sys.stderr.write(
            f"Error: agent-council end marker precedes start marker in {target}. Refusing to modify file.\n"
        )
        sys.exit(1)
    end_after = em.end()
    if existing[end_after:end_after + 2] == "\r\n":
        end_after += 2
    elif existing[end_after:end_after + 1] == "\n":
        end_after += 1
    updated = existing[:sm.start()] + block + existing[end_after:]
else:
    if not existing:
        updated = block
    elif existing.endswith("\n\n") or existing.endswith("\r\n\r\n"):
        updated = existing + block
    elif existing.endswith("\n"):
        updated = existing + "\n" + block
    else:
        updated = existing + "\n\n" + block

# Atomic write in resolved parent directory (preserving original permissions if any)
mode = resolved.stat().st_mode if resolved.is_file() else 0o644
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
    ok "rule synced in $target"
  else
    warn "skipped $target due to error above"
    HAD_ERRORS=1
  fi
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

exit "$HAD_ERRORS"
