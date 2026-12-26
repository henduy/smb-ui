#!/usr/bin/env bash
set -euo pipefail

APP_NAME="smb-ui"
INSTALL_DIR="/opt/smb-ui"
VENV_DIR="$INSTALL_DIR/.venv"
BIN_LINK="/usr/local/bin/$APP_NAME"
DOC_DIR="/usr/share/doc/$APP_NAME"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SCRIPT_PATH="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"
SRC_APP="$SCRIPT_DIR/smb-ui.py"
SRC_REQ="$SCRIPT_DIR/requirements.txt"
SRC_README="$SCRIPT_DIR/README.md"
SRC_LICENSE="$SCRIPT_DIR/LICENSE"

# Refuse to elevate a script from a checkout other local users can modify.
if [[ -L "$SCRIPT_PATH" ]]; then
    echo "Error: the installer must not be a symlink: $SCRIPT_PATH" >&2
    exit 1
fi
SCRIPT_MODE="$(stat -c %a "$SCRIPT_DIR")"
if (( (8#$SCRIPT_MODE & 022) != 0 )); then
    echo "Error: source directory is writable by group or others: $SCRIPT_DIR" >&2
    exit 1
fi

if [[ "$(id -u)" -ne 0 ]]; then
    echo "This installer needs root privileges. Re-running with sudo..." >&2
    exec /usr/bin/sudo "$SCRIPT_PATH" "$@"
fi

require_safe_dir() {
    local dir="$1"
    local uid mode
    if [[ -L "$dir" ]]; then
        echo "Error: $dir must not be a symlink." >&2
        exit 1
    fi
    if [[ ! -d "$dir" ]]; then
        echo "Error: missing system directory: $dir" >&2
        exit 1
    fi
    uid="$(stat -c %u "$dir")"
    mode="$(stat -c %a "$dir")"
    if [[ "$uid" -ne 0 ]] || (( (8#$mode & 022) != 0 )); then
        echo "Error: $dir is not root-owned or is writable by others." >&2
        exit 1
    fi
}

require_safe_dir /opt
require_safe_dir /usr/local/bin
require_safe_dir /usr/share
if [[ -e "$INSTALL_DIR" || -L "$INSTALL_DIR" ]]; then
    if [[ -L "$INSTALL_DIR" ]]; then
        echo "Error: $INSTALL_DIR is a symlink." >&2
        exit 1
    fi
    require_safe_dir "$INSTALL_DIR"
fi

command -v python3 >/dev/null 2>&1 || {
    echo "Error: python3 is required." >&2
    exit 1
}

for file in "$SRC_APP" "$SRC_REQ"; do
    [[ -f "$file" ]] || {
        echo "Error: missing source file: $file" >&2
        exit 1
    }
done

echo "Installing $APP_NAME to $INSTALL_DIR..."
install -d -m 755 "$INSTALL_DIR"
install -m 644 "$SRC_APP" "$INSTALL_DIR/smb-ui.py"
install -m 644 "$SRC_REQ" "$INSTALL_DIR/requirements.txt"

if [[ -f "$SRC_README" ]]; then
    install -m 644 "$SRC_README" "$INSTALL_DIR/README.md"
fi
if [[ -f "$SRC_LICENSE" ]]; then
    install -m 644 "$SRC_LICENSE" "$INSTALL_DIR/LICENSE"
fi

if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    echo "Creating virtual environment..."
    python3 -m venv "$VENV_DIR"
fi

echo "Installing Python dependencies..."
"$VENV_DIR/bin/python" -m pip install \
    --no-cache-dir --only-binary=:all: --require-hashes \
    -r "$INSTALL_DIR/requirements.txt"

echo "Creating launcher $BIN_LINK..."
launcher_tmp="$(mktemp /usr/local/bin/.smb-ui-XXXXXX)"
trap 'rm -f "$launcher_tmp"' EXIT
cat > "$launcher_tmp" <<EOF
#!/bin/sh
exec "$VENV_DIR/bin/python" "$INSTALL_DIR/smb-ui.py" "\$@"
EOF
chmod 755 "$launcher_tmp"
mv -f -T "$launcher_tmp" "$BIN_LINK"
trap - EXIT

if [[ -f "$SRC_README" || -f "$SRC_LICENSE" ]]; then
    install -d -m 755 "$DOC_DIR"
    if [[ -f "$SRC_README" ]]; then
        install -m 644 "$SRC_README" "$DOC_DIR/README.md"
    fi
    if [[ -f "$SRC_LICENSE" ]]; then
        install -m 644 "$SRC_LICENSE" "$DOC_DIR/LICENSE"
    fi
fi

if ! command -v testparm >/dev/null 2>&1; then
    echo >&2
    echo "Warning: 'testparm' was not found. Install it with:" >&2
    echo "  Debian/Ubuntu: sudo apt install samba-common-bin" >&2
    echo "  Fedora/RHEL:   sudo dnf install samba-common-tools" >&2
    echo "  openSUSE:      sudo zypper install samba" >&2
    echo "  Arch:          sudo pacman -S samba" >&2
fi

echo
echo "Installation complete. Start the app with: $APP_NAME"
