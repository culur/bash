#!/usr/bin/env bash

# Ensure git exists
ensure_git_exists() {
  if ! command -v git > /dev/null 2>&1; then
    echo "Error: git is not installed." >&2
    if [[ "${OSTYPE:-}" == msys* || "${OSTYPE:-}" == cygwin* || "${OSTYPE:-}" == win32* ]]; then
      echo "On Windows, install it with Scoop first: scoop install git" >&2
      echo "If Scoop is unavailable, use WinGet: winget install Git.Git" >&2
    fi
    exit 1
  fi
}

# Ensure gum exists
ensure_gum_exists() {
  if ! command -v gum > /dev/null 2>&1; then
    echo "Error: gum is not installed." >&2
    if [[ "${OSTYPE:-}" == msys* || "${OSTYPE:-}" == cygwin* || "${OSTYPE:-}" == win32* ]]; then
      echo "On Windows, install it with Scoop first: scoop install charm-gum" >&2
      echo "If Scoop is unavailable, use WinGet: winget install charmbracelet.gum" >&2
    else
      echo "Install it from https://github.com/charmbracelet/gum" >&2
    fi
    exit 1
  fi
}

# Ensure inside a git repository
ensure_inside_a_git_repository() {
  if ! git rev-parse --is-inside-work-tree > /dev/null 2>&1; then
    echo "Error: not inside a Git repository." >&2
    exit 1
  fi
}

# Ensure there is at least one commit
ensure_at_least_one_commit() {
  if ! git rev-parse --verify HEAD > /dev/null 2>&1; then
    echo "Error: repository has no commits yet." >&2
    exit 1
  fi
}

# Ensure no sequential operation (rebase, merge, cherry-pick, etc.) is in progress.
ensure_no_git_operation_in_progress() {
  local git_dir
  git_dir="$(git rev-parse --git-dir)"
  if [ -d "${git_dir}/sequencer" ] \
    || [ -d "${git_dir}/rebase-apply" ] \
    || [ -d "${git_dir}/rebase-merge" ] \
    || [ -f "${git_dir}/MERGE_HEAD" ]; then
    echo "Error: A git operation (rebase, merge, cherry-pick, etc.) is already in progress." >&2
    echo "Please resolve it before running this script." >&2
    exit 1
  fi
}

# Ensure not in a detached HEAD state.
ensure_not_detached_head() {
  if [ "$(git rev-parse --abbrev-ref HEAD)" = "HEAD" ]; then
    echo "Error: Detached HEAD is not supported. Please checkout a named branch first." >&2
    exit 1
  fi
}

# --- Safe stash helpers -------------------------------------------------------
# Stash entries are tracked by commit SHA, never by position (stash@{0}), so a
# push that records nothing can never cause an older user stash to be applied
# or dropped. Call these helpers inside `if` so `set -e` does not abort midway.

STASH_SHA=""

# Stash tracked, staged and untracked changes. Sets STASH_SHA to the new entry,
# or to "" when git recorded nothing (e.g. only a submodule is dirty).
stash_save() {
  local msg="$1" before after
  STASH_SHA=""
  before="$(git rev-parse -q --verify refs/stash || true)"
  git stash push -q --include-untracked -m "$msg" || return
  after="$(git rev-parse -q --verify refs/stash || true)"
  if [ -n "$after" ] && [ "$after" != "$before" ]; then
    STASH_SHA="$after"
  fi
}

# Apply the saved stash (restoring the index when possible). Never drops it.
# Returns non-zero when the apply failed; the stash entry stays intact.
stash_apply_saved() {
  [ -n "$STASH_SHA" ] || return 0
  git stash apply --index -q "$STASH_SHA" 2> /dev/null && return 0
  git stash apply -q "$STASH_SHA"
}

# Drop the saved stash entry, located by SHA. No-op when it is not in the list.
stash_drop_saved() {
  [ -n "$STASH_SHA" ] || return 0
  local i=0 sha
  while IFS= read -r sha; do
    if [ "$sha" = "$STASH_SHA" ]; then
      git stash drop -q "stash@{$i}" || return
      STASH_SHA=""
      return 0
    fi
    i=$((i + 1))
  done < <(git stash list --format=%H)
  STASH_SHA=""
}

# Re-apply the saved stash after `git reset --hard`. Untracked files restored by
# an earlier apply survive the reset and would make the apply fail, so remove
# the paths stored in the stash's untracked tree first (their content is safe
# inside the stash).
stash_reapply_after_reset() {
  [ -n "$STASH_SHA" ] || return 0
  if git rev-parse -q --verify "${STASH_SHA}^3" > /dev/null; then
    local top path
    top="$(git rev-parse --show-toplevel)"
    while IFS= read -r -d '' path; do
      rm -f -- "${top}/${path}"
    done < <(git ls-tree -r -z --name-only "${STASH_SHA}^3")
  fi
  stash_apply_saved
}

# Tell the user where their changes are when they could not be restored.
stash_report_kept() {
  [ -n "$STASH_SHA" ] || return 0
  echo "Warning: could not restore your working changes automatically." >&2
  echo "They are kept in stash ${STASH_SHA}." >&2
  echo "Restore them manually with: git stash apply ${STASH_SHA}" >&2
}
