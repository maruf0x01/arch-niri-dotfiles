#!/usr/bin/env bash
# =============================================================================
# One-command TTY Bootstrapper for Arch Linux + Niri + DMS Dotfiles
# Usage from fresh Arch Linux TTY:
#   bash <(curl -sL https://raw.githubusercontent.com/maruf0x01/arch-niri-dotfiles/main/bootstrap.sh)
# =============================================================================

set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/maruf0x01/arch-niri-dotfiles.git}"
REPO_BRANCH="${REPO_BRANCH:-main}"
INSTALL_DIR="${INSTALL_DIR:-$HOME/arch-niri-dotfiles}"

CYAN='\033[0;36m'
GREEN='\033[0;32m'
RED='\033[0;31m'
BOLD='\033[1m'
RESET='\033[0m'

if [[ "$EUID" -eq 0 ]]; then
    echo -e "${RED}[ERR]${RESET} Run this as your regular sudo user, NOT root!"
    exit 1
fi

if [[ ! -f /etc/arch-release ]]; then
    echo -e "${RED}[ERR]${RESET} This bootstrapper is built for Arch Linux."
    exit 1
fi

echo -e "${CYAN}${BOLD}"
cat <<'EOF'
   _             _       _   _ _      _   ____  __  __ ____
  / \   _ __ ___| |__   | \ | (_)_ __(_) |  _ \|  \/  / ___|
 / _ \ | '__/ __| '_ \  |  \| | | '__| | | | | | |\/| \___ \
/ ___ \| | | (__| | | | | |\  | | |  | | | |_| | |  | |___) |
/_/   \_\_|  \___|_| |_| |_| \_|_|_|  |_| |____/|_|  |_|____/
                   Arch Linux + Niri + DMS
EOF
echo -e "${RESET}"

echo -e "${CYAN}[INFO]${RESET} Ensuring git is installed..."
if ! command -v git >/dev/null 2>&1; then
    sudo pacman -Sy --noconfirm --needed git
fi

if [[ -d "$INSTALL_DIR/.git" ]]; then
    echo -e "${GREEN}[OK]${RESET} Existing repo found at $INSTALL_DIR — pulling latest changes..."
    git -C "$INSTALL_DIR" pull --ff-only origin "$REPO_BRANCH" || true
else
    echo -e "${CYAN}[INFO]${RESET} Cloning $REPO_URL -> $INSTALL_DIR..."
    git clone --branch "$REPO_BRANCH" "$REPO_URL" "$INSTALL_DIR"
fi

chmod +x "$INSTALL_DIR/install.sh" "$INSTALL_DIR/sync.sh" "$INSTALL_DIR/scripts/"*.sh
exec "$INSTALL_DIR/install.sh" "$@"
