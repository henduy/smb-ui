#!/usr/bin/env bash
set -euo pipefail

APP_NAME="smb-ui"
INSTALL_DIR="/opt/smb-ui"
BIN_LINK="/usr/local/bin/$APP_NAME"
DOC_DIR="/usr/share/doc/$APP_NAME"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SCRIPT_PATH="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"

if [[ -L "$SCRIPT_PATH" ]]; then
    echo "Error: the uninstaller must not be a symlink: $SCRIPT_PATH" >&2
    exit 1
fi

if [[ "$(id -u)" -ne 0 ]]; then
    echo "This uninstaller needs root privileges. Re-running with sudo..." >&2
    exec /usr/bin/sudo "$SCRIPT_PATH" "$@"
fi

echo "Removing $APP_NAME..."
rm -f -- "$BIN_LINK"
rm -rf -- "$INSTALL_DIR" "$DOC_DIR"

echo "Uninstalled. Your Samba configuration files were not touched."
