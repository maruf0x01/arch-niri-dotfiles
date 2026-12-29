#!/usr/bin/env bash
# =============================================================================
# Arch Linux + Niri + DMS Modular Installer (HyDE + ML4W Style)
# =============================================================================

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export REPO_DIR

# shellcheck source=scripts/lib.sh
source "$REPO_DIR/scripts/lib.sh"

MODE="interactive"
INSTALL_OPTIONAL=1
INSTALL_FLATPAK=1
INSTALL_WALLPAPER_PACK=1
DOTFILES_ONLY=0

usage() {
    cat <<EOF
Usage: ./install.sh [OPTIONS]

Options:
  --all            Install Core + Optional packages, Flatpaks, wallpapers pack, dotfiles, system tweaks & plugins
  --core-only      Install ONLY Core Niri + DMS desktop, dotfiles, system tweaks & plugins (skip optional apps & 2.6GB pack)
  --dotfiles-only  Restore ONLY dotfiles, wallpapers, symlinks & dconf (skip package installation)
  --no-flatpak     Skip Flatpak apps
  --no-wallpapers  Skip downloading the 2.6GB full Wallpaper & Live Wallpaper release pack
  --yes, -y        Auto-confirm prompts
  --dry-run        Preview actions without modifying the system
  -h, --help       Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --all)           MODE="all"; AUTO_YES=1; INSTALL_OPTIONAL=1; INSTALL_FLATPAK=1; INSTALL_WALLPAPER_PACK=1 ;;
        --core-only)     MODE="core"; INSTALL_OPTIONAL=0; INSTALL_FLATPAK=0; INSTALL_WALLPAPER_PACK=0 ;;
        --dotfiles-only) MODE="dotfiles"; DOTFILES_ONLY=1; INSTALL_WALLPAPER_PACK=0 ;;
        --no-flatpak)    INSTALL_FLATPAK=0 ;;
        --no-wallpapers) INSTALL_WALLPAPER_PACK=0 ;;
        --yes|-y)        AUTO_YES=1 ;;
        --dry-run)       DRY_RUN=1 ;;
        -h|--help)       usage; exit 0 ;;
        *)               log_err "Unknown option: $1"; usage; exit 1 ;;
    esac
    shift
done

export DRY_RUN AUTO_YES INSTALL_OPTIONAL INSTALL_FLATPAK INSTALL_WALLPAPER_PACK

require_non_root
require_arch

echo -e "${CYAN}${BOLD}"
cat <<'EOF'
╔══════════════════════════════════════════════════════════╗
║        Arch Linux + Niri + DMS Dotfiles Installer        ║
║                  by maruf0x01                            ║
╚══════════════════════════════════════════════════════════╝
EOF
echo -e "${RESET}"

if [[ "$DRY_RUN" == "1" ]]; then
    log_warn "Running in DRY-RUN mode — no changes will be applied."
fi

# Interactive choices when no explicit preset flag was passed
if [[ "$MODE" == "interactive" && "$AUTO_YES" != "1" ]]; then
    echo -e "${BOLD}What would you like to install?${RESET}"
    echo "  1) Full Setup  (Core Niri + DMS + All Optional Apps + Flatpaks + Configs)"
    echo "  2) Core Only   (Core Niri + DMS + Zsh + Ghostty + Configs — skip heavy optional apps)"
    echo "  3) Dotfiles    (Restore configs, wallpapers & dconf only — no package installs)"
    echo
    read -r -p "$(echo -e "${BOLD}Select [1/2/3]${RESET} (default: 1): ")" choice || true
    case "${choice:-1}" in
        1)
            INSTALL_OPTIONAL=1
            INSTALL_FLATPAK=1
            DOTFILES_ONLY=0
            if confirm "Download full 2.6GB Wallpaper & Live Wallpaper pack from GitHub Releases?" "y"; then
                INSTALL_WALLPAPER_PACK=1
            else
                INSTALL_WALLPAPER_PACK=0
            fi
            ;;
        2) INSTALL_OPTIONAL=0; INSTALL_FLATPAK=0; INSTALL_WALLPAPER_PACK=0; DOTFILES_ONLY=0 ;;
        3) DOTFILES_ONLY=1; INSTALL_WALLPAPER_PACK=0 ;;
        *) log_err "Invalid choice."; exit 1 ;;
    esac
    export INSTALL_OPTIONAL INSTALL_FLATPAK INSTALL_WALLPAPER_PACK
fi

if [[ "$DOTFILES_ONLY" == "1" ]]; then
    bash "$REPO_DIR/scripts/03-dotfiles.sh"
    log_section "Dotfiles Restore Complete!"
    exit 0
fi

init_sudo

bash "$REPO_DIR/scripts/01-aur.sh"
bash "$REPO_DIR/scripts/02-packages.sh"
bash "$REPO_DIR/scripts/03-dotfiles.sh"
bash "$REPO_DIR/scripts/04-system.sh"
bash "$REPO_DIR/scripts/05-services.sh"
bash "$REPO_DIR/scripts/06-shell-plugins.sh"

log_section "Installation Complete!"
echo -e "${GREEN}${BOLD}Everything is installed and configured!${RESET}"
echo
echo "Next steps:"
echo "  1. Reboot into your new Niri + DMS desktop:  sudo reboot"
echo "  2. Select 'Niri' in SDDM and log in."
echo "  3. (Optional) If using Musixmatch lyrics, add your token in DMS → Plugins → Music Lyrics."
echo "  4. (Optional) For Spicetify: launch Spotify once, log in, then run: spicetify backup apply"
echo
if confirm "Reboot now?" "n"; then
    run_cmd sudo reboot
fi
