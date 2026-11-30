#!/usr/bin/env bash
# Install the git hooks (hooks/pre-commit, hooks/pre-push: scripts/fast_checks.sh) and the tool
# they need: ruff at CI's pinned version, as Astral's standalone binary (no venv), checked
# against the release's sha256, in ~/.cache/blinky-tools/ruff-<version>/.
#
# Usage: scripts/install-hooks.sh   (once per clone; blinky-console's `npm install` runs it too)

set -euo pipefail
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"

git config core.hooksPath hooks
chmod +x hooks/* scripts/fast_checks.sh
echo "hooks: core.hooksPath = hooks ($(ls hooks | tr '\n' ' '))"

VER="$(scripts/fast_checks.sh --ruff-version)"
DEST="$HOME/.cache/blinky-tools/ruff-$VER"
if [ -x "$DEST/ruff" ] && [ "$("$DEST/ruff" --version | awk '{print $2}')" = "$VER" ]; then
    echo "ruff $VER: $DEST/ruff"
    exit 0
fi

case "$(uname -s)-$(uname -m)" in
Linux-aarch64) TRIPLE=aarch64-unknown-linux-gnu ;;
Linux-x86_64) TRIPLE=x86_64-unknown-linux-gnu ;;
Darwin-arm64) TRIPLE=aarch64-apple-darwin ;;
Darwin-x86_64) TRIPLE=x86_64-apple-darwin ;;
*) echo "no ruff binary known for $(uname -s)-$(uname -m): install ruff==$VER yourself and set RUFF_BIN" >&2; exit 1 ;;
esac

URL="https://github.com/astral-sh/ruff/releases/download/$VER/ruff-$TRIPLE.tar.gz"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
curl -fsSL "$URL" -o "$TMP/ruff.tar.gz"
curl -fsSL "$URL.sha256" -o "$TMP/ruff.sha256"
want="$(awk '{print $1}' "$TMP/ruff.sha256")"
got="$(sha256sum "$TMP/ruff.tar.gz" 2>/dev/null | awk '{print $1}' || shasum -a 256 "$TMP/ruff.tar.gz" | awk '{print $1}')"
[ -n "$want" ] && [ "$want" = "$got" ] || { echo "ruff download: sha256 $got, release says $want" >&2; exit 1; }
tar -xzf "$TMP/ruff.tar.gz" -C "$TMP"
mkdir -p "$DEST"
install -m 755 "$(find "$TMP" -type f -name ruff | head -1)" "$DEST/ruff"
echo "ruff $VER: $DEST/ruff ($("$DEST/ruff" --version))"
