#!/usr/bin/env bash
# Called by the setup wizard after config.json is written.
# Usage: bash install.sh <plugin_root> <analysis_hour> <analysis_minute> [--detect-secrets]
set -euo pipefail

PLUGIN_ROOT="$1"
HOUR="${2:-17}"
MINUTE="${3:-0}"
INSTALL_PRECOMMIT_HOOK=false
if [[ "${4:-}" == "--detect-secrets" ]]; then
  INSTALL_PRECOMMIT_HOOK=true
fi

# HOUR/MINUTE go into cron lines and arithmetic: validate before any side effect.
if ! [[ "$HOUR" =~ ^[0-9]+$ ]] || (( 10#$HOUR > 23 )); then
  echo "error: HOUR must be a decimal integer 0-23 (got: $HOUR)" >&2
  exit 1
fi
if ! [[ "$MINUTE" =~ ^[0-9]+$ ]] || (( 10#$MINUTE > 59 )); then
  echo "error: MINUTE must be a decimal integer 0-59 (got: $MINUTE)" >&2
  exit 1
fi
HOUR=$((10#$HOUR))
MINUTE=$((10#$MINUTE))

TARGET=~/.claude

echo "Creating directory structure..."
mkdir -p "$TARGET/recursive-self-improvement/proposals"
mkdir -p "$TARGET/recursive-self-improvement/observations"
mkdir -p "$TARGET/recursive-self-improvement/research"
mkdir -p "$TARGET/recursive-self-improvement/config"
mkdir -p "$TARGET/logs"

# The gate's spine_root; every subdir is a category. The SessionStart hook reads
# it only when its configured folder (DEFAULTS in hooks/proposal_counts.py) is missing.
mkdir -p "$TARGET/proposals"
# rsi/ links to the legacy dir, which the daily prompt writes to. A real rsi/
# directory is never replaced.
if [[ ! -e "$TARGET/proposals/rsi" || -L "$TARGET/proposals/rsi" ]]; then
  ln -sfn "$TARGET/recursive-self-improvement/proposals" "$TARGET/proposals/rsi"
fi

for f in observations/observations.jsonl observations/problem_areas.jsonl \
         observations/status.jsonl observations/divergence.log; do
  if [[ ! -f "$TARGET/recursive-self-improvement/$f" ]]; then
    touch "$TARGET/recursive-self-improvement/$f"
  fi
done

GITIGNORE="$TARGET/recursive-self-improvement/.gitignore"
for entry in "observations/" "research/"; do
  if [[ ! -f "$GITIGNORE" ]] || ! grep -qxF "$entry" "$GITIGNORE" 2>/dev/null; then
    echo "$entry" >> "$GITIGNORE"
  fi
done

# Keep gate state out of the pushed proposals tree: gate-log.jsonl is per-host,
# .gate.lock a retired lock path. push-proposals.sh does not exclude them.
SPINE_GITIGNORE="$TARGET/proposals/.gitignore"
for entry in "gate-log.jsonl" ".gate.lock"; do
  if [[ ! -f "$SPINE_GITIGNORE" ]] || ! grep -qxF "$entry" "$SPINE_GITIGNORE" 2>/dev/null; then
    echo "$entry" >> "$SPINE_GITIGNORE"
  fi
done

echo "Copying reference files..."
cp "$PLUGIN_ROOT/references/policy.md" "$TARGET/recursive-self-improvement/config/policy.md"
cp "$PLUGIN_ROOT/references/categories.md" "$TARGET/recursive-self-improvement/config/categories.md"

echo "Copying analysis prompt..."
cp "$PLUGIN_ROOT/prompts/daily-review.md" "$TARGET/recursive-self-improvement/config/prompt.md"

echo "Copying auto-research prompt..."
cp "$PLUGIN_ROOT/prompts/auto-research.md" "$TARGET/recursive-self-improvement/config/auto-research.md"

echo "Installing LLM Guard scanner..."
mkdir -p "$TARGET/recursive-self-improvement/scripts"
cp "$PLUGIN_ROOT/scripts/scan_content.py" "$TARGET/recursive-self-improvement/scripts/scan_content.py"
chmod +x "$TARGET/recursive-self-improvement/scripts/scan_content.py"

echo "Installing push script..."
cp "$PLUGIN_ROOT/scripts/push-proposals.sh" "$TARGET/push-proposals.sh"
chmod +x "$TARGET/push-proposals.sh"

echo "Installing proposal intake gate..."
mkdir -p "$TARGET/scripts"
cp "$PLUGIN_ROOT/scripts/proposal-intake-gate.py" "$TARGET/scripts/proposal-intake-gate.py"
chmod +x "$TARGET/scripts/proposal-intake-gate.py"
# Seeded once: a user's copy holds host-local on_decision callbacks.
if [[ ! -f "$TARGET/proposals/gate-config.json" ]]; then
  cp "$PLUGIN_ROOT/references/gate-config.default.json" "$TARGET/proposals/gate-config.json"
fi

# On NixOS the user crontab is rebuilt from declarative config, so these entries
# are wiped on the next rebuild; there the schedules belong in the host's
# declarative crontab, still invoking the files installed above.
echo "Removing old monthly review cron if present..."
# `grep -v` exits 1 on empty input, which pipefail would make fatal.
(crontab -l 2>/dev/null | { grep -v "# recursive-self-improvement-monthly" || true; }) | crontab -

echo "Installing daily analysis cron job (${HOUR}:${MINUTE})..."
(crontab -l 2>/dev/null | { grep -v "# recursive-self-improvement-analysis" || true; } ; echo "${MINUTE} ${HOUR} * * * cd ~/.claude && claude --model opus --print --allowedTools \"Read Write(~/.claude/recursive-self-improvement/observations/*) Glob Grep Bash(du -sm ~/.claude/recursive-self-improvement/observations/observations.jsonl)\" -p \"\$(cat ~/.claude/recursive-self-improvement/config/prompt.md)\" >> ~/.claude/logs/review-agent.log 2>&1 # recursive-self-improvement-analysis") | crontab -

RESEARCH_MINUTE=$(( (MINUTE + 30) % 60 ))
RESEARCH_HOUR=$(( (HOUR + (MINUTE + 30) / 60) % 24 ))

# No WebSearch/WebFetch: a global deny in settings.json beats --allowedTools,
# headless too. Web lookups go through the research-agent MCP tool.
echo "Installing auto-research cron job (${RESEARCH_HOUR}:${RESEARCH_MINUTE})..."
(crontab -l 2>/dev/null | { grep -v "# recursive-self-improvement-research" || true; } ; echo "${RESEARCH_MINUTE} ${RESEARCH_HOUR} * * * cd ~/.claude && claude --model opus --print --allowedTools \"Read Glob Grep mcp__research-agent__research Write(~/.claude/recursive-self-improvement/research/*) Bash(python3 ~/.claude/recursive-self-improvement/scripts/scan_content.py*)\" -p \"\$(cat ~/.claude/recursive-self-improvement/config/auto-research.md)\" >> ~/.claude/logs/research-agent.log 2>&1 # recursive-self-improvement-research") | crontab -

if [[ "$INSTALL_PRECOMMIT_HOOK" == "true" ]]; then
  echo "Installing pre-commit hook for secret detection..."
  bash "$PLUGIN_ROOT/scripts/install-detect-secrets.sh"
fi

echo "Cleaning up..."
rm -f "$TARGET/tmp/recursive-self-improvement-setup.yml"

echo "Committing configuration..."
# Explicit pathspecs for add and commit, so a user's unrelated staged work is
# neither swept in nor unstaged.
INSTALLED_PATHS=(
  recursive-self-improvement/.gitignore
  proposals/.gitignore
  recursive-self-improvement/config/policy.md
  recursive-self-improvement/config/categories.md
  recursive-self-improvement/config/prompt.md
  recursive-self-improvement/config/auto-research.md
  recursive-self-improvement/scripts/scan_content.py
  push-proposals.sh
  scripts/proposal-intake-gate.py
  proposals/gate-config.json
)
cd "$TARGET"
git add -- "${INSTALLED_PATHS[@]}"
git diff --cached --quiet -- "${INSTALLED_PATHS[@]}" || \
  git commit -m "chore: configure recursive self-improvement" -- "${INSTALLED_PATHS[@]}"

echo "Done."
