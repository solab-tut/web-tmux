#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

VENV_DIR=".venv"
REQUIREMENTS="requirements.txt"
backup_dir=""

# ── uv detection ──────────────────────────────────────────────────────────────
find_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  local candidates=(
    "${HOME}/.local/bin/uv"
    "${XDG_BIN_HOME:-}/uv"
    "${CARGO_HOME:-${HOME}/.cargo}/bin/uv"
  )
  for c in "${candidates[@]}"; do
    if [ -x "$c" ]; then
      echo "$c"
      return 0
    fi
  done
  return 1
}

UV="$(find_uv 2>/dev/null || true)"

if [ -z "$UV" ]; then
  echo "uv is not installed; using the local Python venv fallback."
  echo "To install uv separately, follow: https://docs.astral.sh/uv/getting-started/installation/"
fi

python_is_supported() {
  "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1
}

find_python() {
  local candidate
  for candidate in python3 python3.15 python3.14 python3.13 python3.12 python3.11; do
    if python_is_supported "$candidate"; then
      command -v "$candidate"
      return
    fi
  done
  return 1
}

restore_venv() {
  local status=$?
  if [ "$status" -ne 0 ] && { [ -e "$backup_dir/$VENV_DIR" ] || [ -L "$backup_dir/$VENV_DIR" ]; }; then
    rm -rf -- "$VENV_DIR"
    mv -- "$backup_dir/$VENV_DIR" "$VENV_DIR"
    echo "Restored the previous $VENV_DIR after setup failed." >&2
  fi
  rmdir -- "$backup_dir"
}

# Select a usable interpreter before moving an existing environment. Virtual
# environments embed absolute paths, so create the new one at its final path.
if python_is_supported "$VENV_DIR/bin/python"; then
  echo "Using the existing $VENV_DIR."
else
  if [ -z "$UV" ]; then
    if ! PYTHON="$(find_python)"; then
      echo "ERROR: Python 3.11 or later is required. Install a compatible Python with venv support, or install uv, then rerun ./setup.sh." >&2
      exit 1
    fi
  fi
  if [ -e "$VENV_DIR" ] || [ -L "$VENV_DIR" ]; then
    echo "Recreating $VENV_DIR for Python 3.11 or later."
    backup_dir="$(mktemp -d "$VENV_DIR.backup.XXXXXX")"
    trap restore_venv EXIT
    mv -- "$VENV_DIR" "$backup_dir/"
  fi
  if [ -n "$UV" ]; then
    "$UV" venv "$VENV_DIR" --python '>=3.11'
  else
    "$PYTHON" -m venv "$VENV_DIR"
  fi
fi

if [ -n "$UV" ]; then
  echo "Installing locked dependencies with uv..."
  "$UV" sync --frozen --python "$VENV_DIR/bin/python"
else
  echo "Installing pinned dependencies with pip..."
  "$VENV_DIR/bin/python" -m pip install -r "$REQUIREMENTS"
fi

if [ -n "$backup_dir" ]; then
  trap - EXIT
  rm -rf -- "$backup_dir"
fi

echo ""
echo "Python environment ready."
echo ""
# Tailscale: .web-tmux.env and `tailscale serve`. Asks before it writes or
# runs anything; --yes answers yes for it.
"$VENV_DIR/bin/python" tailscale_setup.py setup "$@"
