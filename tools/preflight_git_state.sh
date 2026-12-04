#!/bin/sh
# Pre-commit / pre-push guard (#672).
#
# The 2.0.0 incident happened because a feature worktree ended up on `main`
# and pushed release commits there. This script makes that state impossible to
# commit from by accident: it refuses to continue unless the current branch is
# a feature branch and HEAD matches it.
#
# Usage:
#   tools/preflight_git_state.sh              # verify only
#   tools/preflight_git_state.sh --expect <branch>
set -eu

expected=
case "${1:-}" in
  --expect)
    [ "$#" -ge 2 ] || { echo 'usage: preflight_git_state.sh [--expect <branch>]' >&2; exit 2; }
    expected=$2
    ;;
  "") ;;
  *) echo "unknown argument: $1" >&2; exit 2 ;;
esac

root=$(git rev-parse --show-toplevel)
branch=$(git rev-parse --abbrev-ref HEAD)
head=$(git rev-parse HEAD)

fail() {
  echo "preflight: $1" >&2
  exit 1
}

# 1. Never commit or push directly from main.
[ "$branch" != "main" ] || fail "refusing to operate on main; create a feature branch"

# 2. The worktree must be the expected one when a branch is requested.
if [ -n "$expected" ] && [ "$branch" != "$expected" ]; then
  fail "expected branch '$expected', found '$branch'"
fi

# 3. No nested git repositories / gitlinks may be staged.
if git ls-files --stage | awk '$1 == "160000" { found = 1 } END { exit !found }'; then
  fail "nested git repository (gitlink) is tracked; run: git rm --cached <path>"
fi

# 4. A nested .git directory inside the tree means someone checked out a
#    worktree in-place; refuse so it cannot be added by `git add -A`.
if [ -d "$root/main/.git" ] || [ -e "$root/main/.git" ]; then
  fail "nested worktree found at $root/main; remove it and keep it out of git"
fi

printf 'preflight ok: branch=%s head=%s\n' "$branch" "$head"
