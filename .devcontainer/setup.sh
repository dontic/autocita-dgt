#!/usr/bin/env bash
set -euo pipefail

USER_NAME="$(id -un)"
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
GH_DIR="$HOME/.config/gh"
# The claude-code feature runs `npm install -g` as root at image build time,
# which leaves the package unwritable for us and breaks Claude's auto-update.
CLAUDE_PKG_DIR="$(npm config get prefix)/lib/node_modules/@anthropic-ai"

# Fix ownership only when the dir exists and isn't already ours. This makes the
# script idempotent: it skips the sudo call on rebuilds where the persisted
# volume is already correct. node_modules is included because the old
# Dockerfile-based container ran as root and left it root-owned on the host.
for dir in "$GH_DIR" "$CLAUDE_DIR" "$CLAUDE_PKG_DIR" node_modules; do
  if [ -d "$dir" ] && [ "$(stat -c '%U' "$dir")" != "$USER_NAME" ]; then
    sudo chown -R "$USER_NAME:$USER_NAME" "$dir"
  fi
done

# Seed an empty Claude config if missing so the extension's first locked save
# can lstat the file (avoids a noisy ENOENT error on a brand-new volume).
if [ ! -s "$CLAUDE_DIR/.claude.json" ]; then
  mkdir -p "$CLAUDE_DIR"
  echo '{}' > "$CLAUDE_DIR/.claude.json"
fi

# Booking bot system deps: Chrome and Xvfb
if ! command -v google-chrome >/dev/null || ! command -v Xvfb >/dev/null; then
  tmp_deb="$(mktemp --suffix=.deb)"
  wget -qO "$tmp_deb" https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$tmp_deb" xvfb
  rm -f "$tmp_deb"
fi

uv sync