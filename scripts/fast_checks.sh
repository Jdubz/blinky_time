#!/usr/bin/env bash
# The fast checks CI runs, run locally on just the files a commit or push changes, so a lint or
# format failure never costs a CI round trip. The git hooks call it (hooks/pre-commit,
# hooks/pre-push; install with scripts/install-hooks.sh); it also runs by hand.
#
#   scripts/fast_checks.sh --staged          the staged files, as staged (pre-commit)
#   scripts/fast_checks.sh --range A..B      the files changed in a range, as of B (pre-push)
#   scripts/fast_checks.sh --all             every tracked file, in the working tree
#   scripts/fast_checks.sh --ruff-version    print the pinned ruff version (CI installs it)
#
# --staged and --range check what is committed or pushed, never the working tree: a snapshot of
# the index (a partly staged file is checked as staged) or of B's tree (a push of a branch
# that isn't checked out), in a temporary directory. Never `git stash`: the stash is shared
# with every worktree and session of the repo.
#
# Each check mirrors a CI step exactly (.github/workflows/pr-validation.yml), with the same
# tool version: ruff is pinned once, in blinky-server/pyproject.toml, and CI installs that pin.
# A check whose tool isn't installed here says so on every run, never silently passes; the
# required ones (ruff) fail with how to install. Bypass once with `git commit --no-verify`.

set -euo pipefail

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"

RED=$'\033[0;31m'
GREEN=$'\033[0;32m'
YELLOW=$'\033[1;33m'
NC=$'\033[0m'

# The pin in a tree's blinky-server/pyproject.toml (default: the working tree).
ruff_pin() {
    sed -n 's/^[[:space:]]*"ruff==\([0-9.]*\)".*/\1/p' "${1:-.}/blinky-server/pyproject.toml" | head -1
}

MODE="${1:-}"
case "$MODE" in
--ruff-version)
    v="$(ruff_pin)"
    [ -n "$v" ] || { echo "no \"ruff==X\" pin in blinky-server/pyproject.toml" >&2; exit 1; }
    echo "$v"
    exit 0
    ;;
--staged) FILES="$(git diff --cached --name-only --diff-filter=ACMR)" ;;
--range)
    [ -n "${2:-}" ] || { echo "usage: $0 --range A..B" >&2; exit 2; }
    FILES="$(git diff --name-only --diff-filter=ACMR "$2")"
    TIP="${2##*..}"
    TIP="${TIP:-HEAD}"
    ;;
--all) FILES="$(git ls-files)" ;;
*)
    sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac

[ -n "$FILES" ] || exit 0

# The tree the checks read: the working tree for --all, else a snapshot (header).
SRC="$ROOT"
GIT_DIR_ABS="$(git rev-parse --absolute-git-dir)"
if [ "$MODE" != "--all" ]; then
    SRC="$(mktemp -d "${TMPDIR:-/tmp}/fast-checks.XXXXXX")"
    trap 'rm -rf "$SRC"' EXIT
    if [ "$MODE" = "--staged" ]; then
        git checkout-index -a --prefix="$SRC/"
    else
        git archive "$TIP" | tar -x -C "$SRC"
    fi
fi

FAILED=0
fail() { echo "${RED}✗ $1${NC}"; FAILED=1; }
ok() { echo "${GREEN}✓ $1${NC}"; }
note() { echo "${YELLOW}! $1${NC}"; }

# The changed files matching a regex, one per line, that exist in the tree checked.
pick() {
    printf '%s\n' "$FILES" | grep -E "$1" | while IFS= read -r f; do
        [ -f "$SRC/$f" ] && printf '%s\n' "$f"
    done || true
}

# -- ruff: the pinned version, from this machine ------------------------------------------------
RUFF=""
find_ruff() {
    local want c
    want="$(ruff_pin "$SRC")"  # the checked tree's pin, as CI would install for it
    [ -n "$want" ] || { fail "no \"ruff==X\" pin in blinky-server/pyproject.toml"; return 1; }
    for c in "${RUFF_BIN:-}" "$HOME/.cache/blinky-tools/ruff-$want/ruff" \
        "$ROOT/blinky-server/venv/bin/ruff" "$(command -v ruff 2>/dev/null || true)"; do
        [ -n "$c" ] && [ -x "$c" ] || continue
        if [ "$("$c" --version 2>/dev/null | awk '{print $2}')" = "$want" ]; then
            RUFF="$c"
            return 0
        fi
    done
    fail "ruff $want (CI's pin) isn't installed here: run scripts/install-hooks.sh"
    return 1
}

# ruff over a file list, from a working directory of the tree checked, as CI runs it.
ruff_step() { # label dir args... -- files...
    local label="$1" dir="$2"
    shift 2
    local args=() files=()
    while [ "$1" != "--" ]; do args+=("$1"); shift; done
    shift
    for f in "$@"; do files+=("$SRC/$f"); done
    if (cd "$SRC/$dir" && "$RUFF" "${args[@]}" "${files[@]}"); then
        ok "$label"
    else
        fail "$label (fix: $RUFF ${args[*]/--check/} <files>, from $dir)"
    fi
}

SERVER_PY="$(pick '^blinky-server/(blinky_server|tests)/.*\.py$')"
TESTBOX_PY="$(pick '^scripts/testbox/.*\.py$')"
BUILD_PY="$(pick '^build-service/.*\.py$')"
if [ -n "$SERVER_PY$TESTBOX_PY$BUILD_PY" ] && find_ruff; then
    if [ -n "$SERVER_PY" ]; then
        # shellcheck disable=SC2086  # one path per line, no spaces in this repo's paths
        ruff_step "blinky-server ruff check" blinky-server check -- $SERVER_PY
        # shellcheck disable=SC2086
        ruff_step "blinky-server ruff format" blinky-server format --check -- $SERVER_PY
    fi
    if [ -n "$TESTBOX_PY" ]; then
        # shellcheck disable=SC2086
        ruff_step "scripts/testbox ruff check" blinky-server check --line-length 100 -- $TESTBOX_PY
        # shellcheck disable=SC2086
        ruff_step "scripts/testbox ruff format" blinky-server format --check --line-length 100 -- $TESTBOX_PY
    fi
    if [ -n "$BUILD_PY" ]; then
        # shellcheck disable=SC2086
        ruff_step "build-service ruff check" build-service check -- $BUILD_PY
    fi
fi

# -- shellcheck on the build host's deploy scripts (CI: Build service) ---------------------------
DEPLOY_SH="$(pick '^deploy/build-host/[^/]+/[^/]+\.sh$')"
if [ -n "$DEPLOY_SH" ]; then
    if command -v shellcheck >/dev/null 2>&1; then
        # shellcheck disable=SC2086
        if (cd "$SRC" && shellcheck $DEPLOY_SH); then ok "shellcheck"; else fail "shellcheck"; fi
    else
        note "shellcheck not installed here: CI checks deploy/build-host/*/*.sh"
    fi
fi

# -- topology (CI: Documentation Check), the changed files only ----------------------------------
ALL="$(pick '.')"
if [ -n "$ALL" ]; then
    # The snapshot isn't a checkout: the repo's git dir with the snapshot as its work tree
    # gives check_topology.py the snapshot as its root (git rev-parse --show-toplevel).
    # shellcheck disable=SC2086
    if out="$(cd "$SRC" && GIT_DIR="$GIT_DIR_ABS" GIT_WORK_TREE="$SRC" \
        python3 scripts/check_topology.py $ALL 2>&1)"; then
        ok "topology"
    else
        printf '%s\n' "$out"
        fail "topology (the repo is public: CLAUDE.md, \"No network topology\")"
    fi
fi

[ "$FAILED" -eq 0 ] || { echo "${RED}fast checks failed${NC}"; exit 1; }
