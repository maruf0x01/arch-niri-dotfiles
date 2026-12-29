#!/usr/bin/env bash
# Step 02: Install Official, AUR, and Flatpak Packages

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

INSTALL_OPTIONAL="${INSTALL_OPTIONAL:-1}"
INSTALL_FLATPAK="${INSTALL_FLATPAK:-1}"

log_section "Step 2/6: Installing Packages"

install_pacman_list() {
    local label="$1"
    local list_file="$2"
    mapfile -t pkgs < <(read_pkg_list "$list_file")
    if [[ ${#pkgs[@]} -eq 0 ]]; then
        log_warn "No packages listed in $list_file"
        return 0
    fi
    log_info "Installing ${#pkgs[@]} ${label} packages via pacman..."
    if ! run_cmd sudo pacman -S --needed --noconfirm "${pkgs[@]}"; then
        log_warn "Batch pacman install failed for $label; retrying individually..."
        for pkg in "${pkgs[@]}"; do
            run_cmd sudo pacman -S --needed --noconfirm "$pkg" || log_warn "Skipped unavailable repo package: $pkg"
        done
    fi
    log_ok "Finished ${label} pacman packages."
}

install_aur_list() {
    local label="$1"
    local list_file="$2"
    mapfile -t pkgs < <(read_pkg_list "$list_file")
    if [[ ${#pkgs[@]} -eq 0 ]]; then
        log_warn "No AUR packages listed in $list_file"
        return 0
    fi
    log_info "Installing ${#pkgs[@]} ${label} AUR packages via yay..."
    if ! run_cmd yay -S --needed --noconfirm --answerdiff None --answerclean None "${pkgs[@]}"; then
        log_warn "Batch AUR install had an issue for $label; retrying individually..."
        for pkg in "${pkgs[@]}"; do
            run_cmd yay -S --needed --noconfirm --answerdiff None --answerclean None "$pkg" \
                || log_warn "Skipped unavailable AUR package: $pkg"
        done
    fi
    log_ok "Finished ${label} AUR packages."
}

# 1. Core packages (always)
install_pacman_list "core" "$REPO_DIR/packages/core.lst"
install_aur_list "core AUR" "$REPO_DIR/packages/core-aur.lst"

# 2. Optional packages
if [[ "$INSTALL_OPTIONAL" == "1" ]]; then
    install_pacman_list "optional" "$REPO_DIR/packages/optional.lst"
    install_aur_list "optional AUR" "$REPO_DIR/packages/optional-aur.lst"
else
    log_info "Skipping optional repo & AUR packages (--core-only)."
fi

# 3. Flatpak apps
if [[ "$INSTALL_OPTIONAL" == "1" && "$INSTALL_FLATPAK" == "1" ]]; then
    if command -v flatpak >/dev/null 2>&1 || [[ "$DRY_RUN" == "1" ]]; then
        log_info "Configuring Flathub and installing Flatpak apps..."
        run_cmd flatpak remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
        mapfile -t fp_apps < <(read_pkg_list "$REPO_DIR/packages/flatpak.lst")
        for app in "${fp_apps[@]}"; do
            run_cmd flatpak install -y flathub "$app" || log_warn "Failed to install Flatpak: $app"
        done
        log_ok "Finished Flatpak apps."
    else
        log_warn "flatpak not found; skipping Flatpak apps."
    fi
fi
