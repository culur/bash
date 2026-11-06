#!/usr/bin/env bash
# git-move: Interactively select and move one or multiple commits after a target commit in history.

set -euo pipefail

SOURCE="${BASH_SOURCE[0]}"
while [ -h "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" > /dev/null 2>&1 && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  [[ $SOURCE != /* ]] && SOURCE="$DIR/$SOURCE"
done
script_dir="$(cd -P "$(dirname "$SOURCE")" > /dev/null 2>&1 && pwd)"

# shellcheck disable=SC1091
source "${script_dir}/preconditions.sh"

ensure_git_exists
ensure_gum_exists
ensure_inside_a_git_repository
ensure_at_least_one_commit
ensure_no_git_operation_in_progress
ensure_not_detached_head

cd "$(git rev-parse --show-toplevel)"

show_help() {
  cat << EOF
Usage: git move [NUMBER] [OPTIONS]

Arguments:
  NUMBER                  Number of recent commits to display in interactive menu (default: 50)

Options:
  -h, --help              Show this help message and exit

Examples:
  git move                Interactively select commit(s) from last 50 to move
  git move 15             Interactively select commit(s) from last 15 to move
EOF
}

LIMIT=50

# Parse arguments
while [[ $# -gt 0 ]]; do
  case $1 in
    -h | --help)
      show_help
      exit 0
      ;;
    *)
      if [[ "$1" =~ ^[0-9]+$ ]]; then
        LIMIT="$1"
        shift 1
      else
        echo "Error: Unexpected argument '${1}'." >&2
        show_help
        exit 1
      fi
      ;;
  esac
done

ensure_git_exists
ensure_gum_exists
ensure_inside_a_git_repository
ensure_at_least_one_commit
ensure_no_git_operation_in_progress
ensure_not_detached_head

cd "$(git rev-parse --show-toplevel)"

ORIGINAL_HEAD=$(git rev-parse HEAD)

# Snapshot current entire working tree to check integrity later
TEMP_INDEX=$(mktemp)
GIT_INDEX_FILE=$TEMP_INDEX git read-tree HEAD
GIT_INDEX_FILE=$TEMP_INDEX git add -A
ORIGINAL_WORKTREE_TREE=$(GIT_INDEX_FILE=$TEMP_INDEX git write-tree)
rm -f "$TEMP_INDEX"

has_working_changes=0
restore_failed=0
if [ -n "$(git status --porcelain)" ]; then
  stash_save "git-move temp stash"
  if [ -n "$STASH_SHA" ]; then
    has_working_changes=1
  fi
fi

# Restore the stash created above (by SHA). Always returns 0; check $restore_failed.
#   drop        (default) apply, then drop the stash only if the apply succeeded
#   keep        apply but keep the stash (caller drops it after verification)
#   after_reset re-apply after `git reset --hard`, then drop on success
restore_working_files() {
  [ "$has_working_changes" -eq 1 ] || return 0
  local mode="${1:-drop}" applied=0
  if [ "$mode" = "after_reset" ]; then
    if stash_reapply_after_reset; then applied=1; fi
  else
    if stash_apply_saved; then applied=1; fi
  fi
  if [ "$applied" -eq 0 ]; then
    restore_failed=1
    stash_report_kept
    has_working_changes=0
  elif [ "$mode" != "keep" ]; then
    stash_drop_saved || true
    has_working_changes=0
  fi
}

commit_list=$(git log --oneline --max-count="$LIMIT")
if [[ -z "$commit_list" ]]; then
  echo "Error: No commits found." >&2
  restore_working_files
  exit 1
fi

echo "Select commit(s) to move (Tab/Space to select, Enter to confirm):"
if ! selection=$(echo "$commit_list" | gum choose --no-limit); then
  echo "Info: no selection made. Nothing to do."
  restore_working_files
  exit 0
fi

if [[ -z "$selection" ]]; then
  echo "Info: no selection made. Nothing to do."
  restore_working_files
  exit 0
fi

selected_hashes=()
while IFS= read -r line; do
  [ -z "$line" ] && continue
  short_h=$(echo "$line" | awk '{print $1}')
  full_h=$(git rev-parse "$short_h")
  selected_hashes+=("$full_h")
done <<< "$selection"

# Get selected commits in chronological order (oldest first)
mapfile -t ordered_selected_hashes < <(git log --no-walk --topo-order --reverse --format="%H" "${selected_hashes[@]}")

echo ""
echo "Accumulated changes from selected commit(s):"
{
  for h in "${ordered_selected_hashes[@]}"; do
    git diff-tree --no-commit-id --name-status -r --no-renames "$h"
  done
} | awk -f "${script_dir}/git-out-accumulate-changes.awk" | sort -k2
echo ""

# Build list of candidate target commits (LIMIT commits minus selected commits)
target_candidates=""
while IFS= read -r line; do
  [ -z "$line" ] && continue
  short_h=$(echo "$line" | awk '{print $1}')
  full_h=$(git rev-parse "$short_h")
  is_selected=0
  for sel_h in "${selected_hashes[@]}"; do
    if [ "$full_h" = "$sel_h" ]; then
      is_selected=1
      break
    fi
  done
  if [ "$is_selected" -eq 0 ]; then
    if [ -z "$target_candidates" ]; then
      target_candidates="$line"
    else
      target_candidates="${target_candidates}
$line"
    fi
  fi
done <<< "$commit_list"

if [ -z "$target_candidates" ]; then
  echo "Error: No candidate target commit available." >&2
  restore_working_files
  exit 1
fi

echo "Select target commit (selected commit(s) will be placed above / after this commit in history):"
if ! target_selection=$(echo "$target_candidates" | gum choose --limit=1); then
  echo "Info: no target selection made. Nothing to do."
  restore_working_files
  exit 0
fi

if [[ -z "$target_selection" ]]; then
  echo "Info: no target selection made. Nothing to do."
  restore_working_files
  exit 0
fi

target_short=$(echo "$target_selection" | awk '{print $1}')
target_hash=$(git rev-parse "$target_short")

# Find the oldest commit among all involved (selected + target)
all_involved_hashes=("${selected_hashes[@]}" "$target_hash")
oldest_involved_hash=$(git log --no-walk --topo-order --reverse --format="%H" "${all_involved_hashes[@]}" | head -n 1)

if git rev-parse --verify "${oldest_involved_hash}~1" > /dev/null 2>&1; then
  rebase_base="${oldest_involved_hash}~1"
else
  rebase_base="--root"
fi

echo "Starting rebase to move commit(s)..."

tmp_editor=$(mktemp)
trap 'rm -f "$tmp_editor"; if [ "$has_working_changes" -eq 1 ]; then stash_report_kept; fi' EXIT

cat << 'PYEOF' > "$tmp_editor"
import sys, subprocess

selected_hashes = sys.argv[1].split()
target_hash = sys.argv[2].strip()
todo_file = sys.argv[3]

def get_full_hash(short_hash):
    try:
        res = subprocess.run(["git", "rev-parse", short_hash], capture_output=True, text=True, check=True)
        return res.stdout.strip()
    except Exception:
        return short_hash

with open(todo_file, "r", encoding="utf-8") as f:
    lines = f.readlines()

pick_lines = {}
other_lines = []
non_selected_picks = []

for line in lines:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        other_lines.append(line)
        continue
    parts = stripped.split()
    action = parts[0]
    if action in ("pick", "p", "edit", "e", "reword", "r", "squash", "s", "fixup", "f"):
        commit_ref = parts[1]
        full_h = get_full_hash(commit_ref)
        pick_lines[full_h] = line
        if full_h not in selected_hashes:
            non_selected_picks.append(full_h)
    else:
        other_lines.append(line)

new_lines = []
target_inserted = False

for h in non_selected_picks:
    new_lines.append(pick_lines[h])
    if h == target_hash:
        target_inserted = True
        for sel_h in selected_hashes:
            if sel_h in pick_lines:
                new_lines.append(pick_lines[sel_h])

if not target_inserted:
    for sel_h in selected_hashes:
        if sel_h in pick_lines:
            new_lines.append(pick_lines[sel_h])

new_lines.extend(other_lines)

with open(todo_file, "w", encoding="utf-8") as f:
    f.writelines(new_lines)
PYEOF

export GIT_SEQUENCE_EDITOR="python3 '$tmp_editor' '${ordered_selected_hashes[*]}' '$target_hash'"

if ! git rebase -i "${rebase_base}" > /dev/null 2>&1; then
  git rebase --abort > /dev/null 2>&1 || true
  echo ""
  gum style --foreground 196 --bold "Error: Conflict detected during rebase! Rebase aborted."
  restore_working_files
  if [ "$restore_failed" -eq 0 ]; then
    gum style --foreground 82 "Reverted to original state (staged and unstaged files preserved)."
  fi
  exit 1
fi

# Apply without dropping: the stash is the only safe copy until the integrity check passes.
if ! stash_apply_saved; then
  echo "Warning: applying the temporary stash failed; checking file states..." >&2
fi

TEMP_INDEX=$(mktemp)
GIT_INDEX_FILE=$TEMP_INDEX git read-tree HEAD
GIT_INDEX_FILE=$TEMP_INDEX git add -A
FINAL_WORKTREE_TREE=$(GIT_INDEX_FILE=$TEMP_INDEX git write-tree)
rm -f "$TEMP_INDEX"

if [ "$ORIGINAL_WORKTREE_TREE" = "$FINAL_WORKTREE_TREE" ]; then
  echo ""
  if [ "$has_working_changes" -eq 1 ]; then
    stash_drop_saved || true
    has_working_changes=0
  fi
  gum style --foreground 82 "Success! Selected commit(s) moved successfully."
else
  echo ""
  gum style --foreground 196 --bold "Error: Final file states deviate from the original state!"
  git reset --hard "$ORIGINAL_HEAD" > /dev/null
  restore_working_files after_reset
  if [ "$restore_failed" -eq 0 ]; then
    gum style --foreground 82 "Reverted to original state."
  else
    gum style --foreground 196 "Reverted commits; working changes are kept in the stash shown above."
  fi
  exit 1
fi
