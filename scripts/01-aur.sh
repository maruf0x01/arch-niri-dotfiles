#!/usr/bin/env bash
# Step 01: Configure pacman & install yay (AUR helper)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

log_section "Step 1/6: Pacman Setup & AUR Helper (yay)"

# Enable Color and ParallelDownloads in /etc/pacman.conf
if [[ -f /etc/pacman.conf ]]; then
    log_info "Configuring /etc/pacman.conf (Color, ParallelDownloads = 5, ILoveCandy)..."
    if [[ "$DRY_RUN" != "1" ]]; then
        sudo sed -i 's/^#Color$/Color/' /etc/pacman.conf
        sudo sed -i 's/^#ParallelDownloads = .*/ParallelDownloads = 5/' /etc/pacman.conf
        if ! grep -q '^ILoveCandy' /etc/pacman.conf; then
            sudo sed -i '/^Color$/a ILoveCandy' /etc/pacman.conf
        fi
    fi
fi

# Sync databases & ensure base-devel + git
log_info "Updating package databases and installing git + base-devel..."
run_cmd sudo pacman -Syu --noconfirm --needed git base-devel

# Install yay-bin if neither yay nor paru is present
if command -v yay >/dev/null 2>&1; then
    log_ok "yay is already installed ($(yay --version | head -n 1))."
else
    log_info "Installing yay-bin from AUR..."
    if [[ "$DRY_RUN" != "1" ]]; then
        tmp_dir="$(mktemp -d)"
        git clone --depth 1 https://aur.archlinux.org/yay-bin.git "$tmp_dir/yay-bin"
        (cd "$tmp_dir/yay-bin" && makepkg -si --noconfirm --needed)
        rm -rf "$tmp_dir"
    else
        log_info "[DRY-RUN] git clone yay-bin && makepkg -si"
    fi
    log_ok "yay-bin installed successfully."
fi
