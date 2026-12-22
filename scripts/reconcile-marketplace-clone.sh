#!/usr/bin/env bash
#
# Retires a marketplace clone's local marketplace.json overlay once the same
# entry exists upstream, then fast-forwards.
#
# The overlay (a `plugins/<name>` symlink plus its marketplace.json entry) edits
# a tracked file, so `git pull --ff-only` refuses and the clone goes stale. The
# script never stashes and never discards a change it cannot account for: on
# anything beyond the known overlay it aborts, prints the diff, changes nothing.
#
# Usage: scripts/reconcile-marketplace-clone.sh [clone-path]
#        MARKETPLACE_CLONE=/path/to/clone scripts/reconcile-marketplace-clone.sh
#
# Idempotent. Exit codes: 0 reconciled or already reconciled; 1 aborted; a failed
# git fetch or pull exits with git's own code.

set -euo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENTRIES="$HERE/marketplace_entries.py"
[[ -f $ENTRIES ]] || { printf 'ABORT: cannot find %s\n' "$ENTRIES" >&2; exit 1; }

DEFAULT_CLONE="$HOME/.claude/plugins/marketplaces/jonathanmoregard"
CLONE="${1:-${MARKETPLACE_CLONE:-$DEFAULT_CLONE}}"
MANIFEST_REL=".claude-plugin/marketplace.json"
OVERLAY_PLUGIN="${OVERLAY_PLUGIN:-superpowers}"
OVERLAY_PATH_REL="plugins/$OVERLAY_PLUGIN"

say()  { printf '%s\n' "$*"; }
info() { printf '  %s\n' "$*"; }
die()  { printf '\nABORT: %s\n' "$*" >&2; exit 1; }

[[ -d $CLONE ]] || die "no such directory: $CLONE"
git -C "$CLONE" rev-parse --git-dir >/dev/null 2>&1 \
  || die "not a git checkout: $CLONE"
git -C "$CLONE" remote get-url origin >/dev/null 2>&1 \
  || die "$CLONE has no 'origin' remote; nothing to fast-forward from"

BRANCH="$(git -C "$CLONE" symbolic-ref --quiet --short HEAD || true)"
[[ -n $BRANCH ]] || die "$CLONE has a detached HEAD; check out its branch first"
UPSTREAM="$(git -C "$CLONE" rev-parse --abbrev-ref --symbolic-full-name \
              "@{upstream}" 2>/dev/null || true)"
[[ -n $UPSTREAM ]] || die "branch '$BRANCH' has no upstream; set one before reconciling"

say "clone      : $CLONE"
say "branch     : $BRANCH -> $UPSTREAM"

# The symlink is the live-dev wiring: record its target to prove it survives,
# and refuse to go on if it is already broken.
LINK_BEFORE=""
if [[ -L $CLONE/$OVERLAY_PATH_REL ]]; then
  LINK_BEFORE="$(readlink "$CLONE/$OVERLAY_PATH_REL")"
  say "overlay    : $OVERLAY_PATH_REL -> $LINK_BEFORE"
  [[ -d $CLONE/$OVERLAY_PATH_REL ]] \
    || die "$OVERLAY_PATH_REL is a dangling symlink -> $LINK_BEFORE
       Fix the target before reconciling; this script must not paper over it."
elif [[ -e $CLONE/$OVERLAY_PATH_REL ]]; then
  say "overlay    : $OVERLAY_PATH_REL (a real path, not a symlink)"
else
  say "overlay    : $OVERLAY_PATH_REL absent"
fi

PLUGINS_BEFORE="$(python3 "$ENTRIES" \
                   --file "$CLONE/$MANIFEST_REL" 2>/dev/null || true)"

say ""
say "fetching $UPSTREAM ..."
git -C "$CLONE" fetch --quiet origin

UPSTREAM_MANIFEST="$(git -C "$CLONE" show "$UPSTREAM:$MANIFEST_REL" 2>/dev/null || true)"
[[ -n $UPSTREAM_MANIFEST ]] \
  || die "$UPSTREAM has no $MANIFEST_REL — refusing to touch the working tree"

if ! printf '%s' "$UPSTREAM_MANIFEST" \
     | python3 "$ENTRIES" \
         --has-plugin "$OVERLAY_PLUGIN" >/dev/null; then
  die "$UPSTREAM does not yet carry a '$OVERLAY_PLUGIN' entry in $MANIFEST_REL.
       Reconciling now would drop the local entry and unregister the plugin.
       Merge the upstream change first, then re-run."
fi
info "$UPSTREAM carries the '$OVERLAY_PLUGIN' entry"

# Exactly one tracked file may differ, and only in the known way; anything else
# is someone's unfinished work.
DIRTY="$(git -C "$CLONE" status --porcelain=v1 --untracked-files=no)"
CHANGED_FILES="$(printf '%s\n' "$DIRTY" | sed -n 's/^.\{3\}//p' | sed '/^$/d')"

UNEXPECTED="$(printf '%s\n' "$CHANGED_FILES" | grep -v "^$MANIFEST_REL\$" || true)"
if [[ -n $UNEXPECTED ]]; then
  say ""
  say "Local modifications this script does not recognise:"
  printf '%s\n' "$UNEXPECTED" | sed 's/^/    /'
  say ""
  say "--- git diff ---"
  mapfile -t UNEXPECTED_PATHS <<< "$UNEXPECTED"
  git -C "$CLONE" --no-pager diff -- "${UNEXPECTED_PATHS[@]}" || true
  die "refusing to discard unrecognised local work. Nothing was changed.
       Commit, move aside, or revert these yourself, then re-run."
fi

NEEDS_RESTORE=0
if printf '%s\n' "$CHANGED_FILES" | grep -qx "$MANIFEST_REL"; then
  NEEDS_RESTORE=1
  HEAD_MANIFEST="$(git -C "$CLONE" show "HEAD:$MANIFEST_REL")"
  VERDICT="$(printf '%s' "$HEAD_MANIFEST" \
    | python3 "$ENTRIES" \
        --explain-overlay "$OVERLAY_PLUGIN" \
        --working "$CLONE/$MANIFEST_REL" \
        --upstream-json "$UPSTREAM_MANIFEST" || true)"
  if [[ $VERDICT != OK* ]]; then
    say ""
    say "The local $MANIFEST_REL edit is not just the '$OVERLAY_PLUGIN' entry:"
    printf '%s\n' "${VERDICT:-manifest comparison failed}" | sed 's/^/    /'
    say ""
    say "--- git diff -- $MANIFEST_REL ---"
    git -C "$CLONE" --no-pager diff -- "$MANIFEST_REL" || true
    die "refusing to discard an edit that carries more than the known overlay.
       Nothing was changed."
  fi
  info "local $MANIFEST_REL edit is exactly the '$OVERLAY_PLUGIN' entry,"
  info "and it is byte-equal to the entry now upstream — discarding loses nothing"
else
  info "no local $MANIFEST_REL edit (already reconciled)"
fi

# An untracked file at a path the incoming commits add would make `pull` fail
# after the manifest is restored. Catch it while the tree is untouched.
INCOMING="$(git -C "$CLONE" diff --name-only HEAD.."$UPSTREAM" || true)"
if [[ -n $INCOMING ]]; then
  COLLIDE=""
  while IFS= read -r p; do
    [[ -n $p ]] || continue
    if [[ -e $CLONE/$p || -L $CLONE/$p ]] \
       && ! git -C "$CLONE" ls-files --error-unmatch -- "$p" >/dev/null 2>&1; then
      COLLIDE+="$p"$'\n'
    fi
  done <<< "$INCOMING"
  if [[ -n $COLLIDE ]]; then
    say ""
    say "Untracked files sit where incoming commits add tracked files:"
    printf '%s' "$COLLIDE" | sed 's/^/    /'
    die "the fast-forward would overwrite them. Nothing was changed."
  fi
fi

if (( NEEDS_RESTORE )); then
  say ""
  say "restoring $MANIFEST_REL to the tracked version ..."
  git -C "$CLONE" checkout -- "$MANIFEST_REL"
fi

BEHIND="$(git -C "$CLONE" rev-list --count "HEAD..$UPSTREAM")"
say ""
if [[ $BEHIND == 0 ]]; then
  info "already at $UPSTREAM — nothing to fast-forward"
else
  say "fast-forwarding $BEHIND commit(s) ..."
  git -C "$CLONE" pull --ff-only
fi

say ""
say "verifying:"

if [[ -n $LINK_BEFORE ]]; then
  [[ -L $CLONE/$OVERLAY_PATH_REL ]] \
    || die "$OVERLAY_PATH_REL is no longer a symlink — the fast-forward clobbered the overlay"
  LINK_AFTER="$(readlink "$CLONE/$OVERLAY_PATH_REL")"
  [[ $LINK_AFTER == "$LINK_BEFORE" ]] \
    || die "$OVERLAY_PATH_REL now points at $LINK_AFTER (was $LINK_BEFORE)"
  [[ -f $CLONE/$OVERLAY_PATH_REL/.claude-plugin/plugin.json ]] \
    || die "$OVERLAY_PATH_REL/.claude-plugin/plugin.json is not readable through the symlink"
  info "symlink intact: $OVERLAY_PATH_REL -> $LINK_AFTER (plugin.json readable)"
fi

python3 "$ENTRIES" \
  --compare-before "$PLUGINS_BEFORE" \
  --file "$CLONE/$MANIFEST_REL" \
  || die "the plugin set regressed across the fast-forward (see above)"

RESIDUE="$(git -C "$CLONE" status --porcelain=v1)"
if [[ -n $RESIDUE ]]; then
  say ""
  say "  working tree is NOT clean after reconciling:"
  printf '%s\n' "$RESIDUE" | sed 's/^/    /'
  die "the next 'git pull --ff-only' would refuse again. Investigate before
       relying on unattended updates."
fi
info "working tree clean — 'git pull --ff-only' will keep working"

say ""
say "reconciled."
