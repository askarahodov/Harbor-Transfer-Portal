#!/bin/sh
# Pre-commit / pre-push guard (#672).
#
# The 2.0.0 incident happened because a feature worktree ended up on `main`
# and pushed release commits there. This script makes that state impossible to
# commit from by accident: it refuses to continue unless the current branch is
# a real feature branch, HEAD is attached, the expected worktree matches and no
# nested repository is tracked or staged.
#
# Usage:
#   tools/preflight_git_state.sh                        # verify only
#   tools/preflight_git_state.sh --expect <branch>      # also check the branch
#   tools/preflight_git_state.sh --expect <branch> --dest refs/heads/<branch>
#   tools/preflight_git_state.sh --worktree <abs-path>
#
# `--dest` is meant for push: it refuses to push anywhere except the feature
# branch itself (never `main`, never a tag).
set -eu

expected=
expected_worktree=
dest=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --expect)
      [ "$#" -ge 2 ] || { echo 'usage: preflight_git_state.sh [--expect <branch>] [--worktree <path>] [--dest <ref>]' >&2; exit 2; }
      expected=$2
      shift 2
      ;;
    --worktree)
      [ "$#" -ge 2 ] || { echo 'usage: preflight_git_state.sh [--expect <branch>] [--worktree <path>] [--dest <ref>]' >&2; exit 2; }
      expected_worktree=$2
      shift 2
      ;;
    --dest)
      [ "$#" -ge 2 ] || { echo 'usage: preflight_git_state.sh [--expect <branch>] [--worktree <path>] [--dest <ref>]' >&2; exit 2; }
      dest=$2
      shift 2
      ;;
    -h|--help)
      sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

root=$(git rev-parse --show-toplevel)

fail() {
  echo "preflight: $1" >&2
  exit 1
}

# 1. Detached HEAD makes every write ambiguous; refuse it outright.
branch=$(git symbolic-ref --quiet --short HEAD 2>/dev/null) \
  || fail "detached HEAD: check out a feature branch before committing"

# 2. Never commit or push directly from main.
[ "$branch" != "main" ] || fail "refusing to operate on main; create a feature branch"

# 3. The worktree must be the expected one when a branch is requested.
if [ -n "$expected" ] && [ "$branch" != "$expected" ]; then
  fail "expected branch '$expected', found '$branch'"
fi

# 4. The caller may pin the expected worktree path (guards against operating in
#    the wrong checkout of the same branch).
if [ -n "$expected_worktree" ]; then
  expected_root=$(CDPATH= cd -- "$expected_worktree" 2>/dev/null && pwd) \
    || fail "worktree path not found: $expected_worktree"
  actual_root=$(CDPATH= cd -- "$root" && pwd)
  [ "$actual_root" = "$expected_root" ] \
    || fail "expected worktree '$expected_root', running in '$actual_root'"
fi

# 5. No nested git repositories / gitlinks may be tracked or staged.
if git ls-files --stage | awk '$1 == "160000" { found = 1 } END { exit !found }'; then
  fail "nested git repository (gitlink) is tracked; run: git rm --cached <path>"
fi
if git diff --cached --raw | awk '$2 == "160000" { found = 1 } END { exit !found }'; then
  fail "staged gitlink detected; remove it before committing"
fi

# 6. Any nested .git inside the tree means a worktree was checked out in-place,
#    regardless of the directory name.
nested=$(git ls-files --others --exclude-standard --directory | while IFS= read -r entry; do
  case "$entry" in
    */.git|.git) ;;
    *)
      if [ -e "$root/$entry/.git" ]; then
        printf '%s\n' "$entry"
      fi
      ;;
  esac
done)
if [ -n "$nested" ]; then
  fail "nested repository inside the worktree: $nested; remove it and ignore the directory"
fi

# 7. Push destination must be the feature branch itself.
if [ -n "$dest" ]; then
  case "$dest" in
    refs/heads/main|main)
      fail "refusing to push to main"
      ;;
    refs/heads/*)
      dest_branch=${dest#refs/heads/}
      [ "$dest_branch" = "$branch" ] \
        || fail "push destination '$dest_branch' does not match current branch '$branch'"
      ;;
    refs/tags/*|*:*)
      fail "refusing to push '$dest': only the current feature branch is allowed"
      ;;
    *)
      fail "push destination must be refs/heads/<current-branch>, got '$dest'"
      ;;
  esac
fi

head=$(git rev-parse HEAD)
printf 'preflight ok: branch=%s head=%s\n' "$branch" "$head"
