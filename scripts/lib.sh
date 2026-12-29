#!/usr/bin/env bash
# Shared helper functions for arch-niri-dotfiles installer

set -euo pipefail

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
RESET='\033[0m'

# Resolve repo root
REPO_DIR="${REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/.dotfiles-backup-$(date +%Y%m%d-%H%M%S)}"
DRY_RUN="${DRY_RUN:-0}"
AUTO_YES="${AUTO_YES:-0}"

log_info()    { echo -e "${BLUE}[INFO]${RESET} $*"; }
log_ok()      { echo -e "${GREEN}[OK]${RESET}   $*"; }
log_warn()    { echo -e "${YELLOW}[WARN]${RESET} $*"; }
log_err()     { echo -e "${RED}[ERR]${RESET}  $*" >&2; }
log_section() {
    echo -e "\n${CYAN}${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
    echo -e "${CYAN}${BOLD}  $*${RESET}"
    echo -e "${CYAN}${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}\n"
}

run_cmd() {
    if [[ "$DRY_RUN" == "1" ]]; then
        echo -e "${YELLOW}[DRY-RUN]${RESET} $*"
        return 0
    fi
    "$@"
}

confirm() {
    local prompt="$1"
    local default="${2:-y}"
    if [[ "$AUTO_YES" == "1" ]]; then
        return 0
    fi
    local hint="[Y/n]"
    [[ "$default" == "n" ]] && hint="[y/N]"
    local reply
    read -r -p "$(echo -e "${BOLD}${prompt}${RESET} ${hint}: ")" reply || true
    reply="${reply:-$default}"
    [[ "$reply" =~ ^[Yy]$ ]]
}

# Read package list file (strips comments and blank lines)
read_pkg_list() {
    local file="$1"
    [[ -f "$file" ]] || return 0
    grep -vE '^\s*(#|$)' "$file" | sed 's/#.*//' | awk '{print $1}' | grep -v '^$'
}

# Check we are not running as root
require_non_root() {
    if [[ "$EUID" -eq 0 ]]; then
        log_err "Do NOT run this installer as root! Run as your regular sudo user."
        exit 1
    fi
}

# Check Arch Linux
require_arch() {
    if [[ ! -f /etc/arch-release ]]; then
        log_err "This installer is designed for Arch Linux (/etc/arch-release not found)."
        exit 1
    fi
}

# Keep sudo alive during long installs
init_sudo() {
    if [[ "$DRY_RUN" == "1" ]]; then
        return 0
    fi
    log_info "Requesting sudo privileges..."
    sudo -v
    (
        while true; do
            sudo -n true 2>/dev/null || exit 0
            sleep 50
            kill -0 "$$" 2>/dev/null || exit 0
        done
    ) &
    SUDO_KEEPALIVE_PID=$!
    trap '[[ -n "${SUDO_KEEPALIVE_PID:-}" ]] && kill "$SUDO_KEEPALIVE_PID" 2>/dev/null || true' EXIT
}

# Backup existing target before overwriting
backup_path() {
    local target="$1"
    if [[ -e "$target" || -L "$target" ]]; then
        local rel="${target#"$HOME/"}"
        local dest="$BACKUP_DIR/$rel"
        if [[ "$DRY_RUN" == "1" ]]; then
            log_info "[DRY-RUN] Backup $target -> $dest"
            return 0
        fi
        mkdir -p "$(dirname "$dest")"
        cp -a "$target" "$dest"
    fi
}

# Expand __HOME__ placeholder to current user's $HOME in text files
expand_home_placeholders() {
    local target_dir="$1"
    if [[ "$DRY_RUN" == "1" ]]; then
        log_info "[DRY-RUN] Expand __HOME__ -> $HOME under $target_dir"
        return 0
    fi
    local escaped_home
    escaped_home=$(printf '%s\n' "$HOME" | sed 's/[&/\]/\\&/g')
    while IFS= read -r -d '' file; do
        if grep -Iq '__HOME__' "$file" 2>/dev/null; then
            sed -i "s|__HOME__|${escaped_home}|g" "$file"
        fi
    done < <(find "$target_dir" -type f -print0 2>/dev/null)
}
