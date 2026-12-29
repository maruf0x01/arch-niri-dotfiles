#!/usr/bin/env bash
# Step 06: Oh My Zsh + Powerlevel10k, DMS Plugins Restore, Fonts & Optional Extras

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

INSTALL_OPTIONAL="${INSTALL_OPTIONAL:-1}"

log_section "Step 6/6: Shell (Zsh + P10k), DMS Plugins & Extras"

# 1. Oh My Zsh
if [[ ! -d "$HOME/.oh-my-zsh" ]]; then
    log_info "Installing Oh My Zsh (unattended, keeping your .zshrc)..."
    if [[ "$DRY_RUN" != "1" ]]; then
        RUNZSH=no CHSH=no KEEP_ZSHRC=yes \
            sh -c "$(curl -fsSL https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)" "" --unattended \
            || log_warn "Oh My Zsh install had an issue."
    else
        log_info "[DRY-RUN] Install Oh My Zsh"
    fi
else
    log_ok "Oh My Zsh is already installed."
fi

# 2. Custom Zsh plugins & Powerlevel10k theme
ZSH_CUSTOM="${ZSH_CUSTOM:-$HOME/.oh-my-zsh/custom}"

clone_if_missing() {
    local url="$1"
    local dest="$2"
    if [[ -d "$dest" ]]; then
        log_ok "Already present: $(basename "$dest")"
        return 0
    fi
    log_info "Cloning $(basename "$dest")..."
    run_cmd git clone --depth 1 "$url" "$dest" || log_warn "Failed to clone $url"
}

clone_if_missing "https://github.com/romkatv/powerlevel10k.git"               "$ZSH_CUSTOM/themes/powerlevel10k"
clone_if_missing "https://github.com/zsh-users/zsh-autosuggestions.git"       "$ZSH_CUSTOM/plugins/zsh-autosuggestions"
clone_if_missing "https://github.com/zsh-users/zsh-syntax-highlighting.git"   "$ZSH_CUSTOM/plugins/zsh-syntax-highlighting"
clone_if_missing "https://github.com/Aloxaf/fzf-tab.git"                      "$ZSH_CUSTOM/plugins/fzf-tab"

# 3. Set Zsh as default login shell
if command -v zsh >/dev/null 2>&1; then
    current_shell="$(getent passwd "$USER" | cut -d: -f7)"
    zsh_path="$(command -v zsh)"
    if [[ "$current_shell" != "$zsh_path" ]]; then
        log_info "Setting default shell for $USER to $zsh_path..."
        run_cmd sudo chsh -s "$zsh_path" "$USER" || log_warn "Could not change default shell automatically."
    else
        log_ok "Default shell is already $zsh_path."
    fi
fi

# 4. Restore DMS plugins from plugins.lock.json
if command -v dms >/dev/null 2>&1 && [[ -f "$HOME/.config/dms/plugins.lock.json" ]]; then
    log_info "Restoring DMS plugins from plugins.lock.json..."
    run_cmd dms plugins restore || log_warn "Some DMS plugins failed to restore; retry later with: dms plugins restore"
else
    log_warn "Skipping DMS plugin restore (dms CLI or plugins.lock.json not found)."
fi

# 5. Optional: lyrics-on-panel backend (for Universal-Mpris-LyricServer.service)
if [[ "$INSTALL_OPTIONAL" == "1" ]]; then
    if [[ ! -d "$HOME/.local/share/lyrics-on-panel" ]]; then
        log_info "Cloning lyrics-on-panel..."
        run_cmd git clone --depth 1 https://github.com/KangweiZhu/lyrics-on-panel.git "$HOME/.local/share/lyrics-on-panel" \
            || log_warn "Failed to clone lyrics-on-panel."
    fi
fi

# 6. Optional: Spicetify CLI (if Spotify is installed)
if [[ "$INSTALL_OPTIONAL" == "1" ]] && command -v spotify >/dev/null 2>&1; then
    if [[ ! -d "$HOME/.spicetify" ]]; then
        log_info "Installing Spicetify CLI..."
        if [[ "$DRY_RUN" != "1" ]]; then
            curl -fsSL https://raw.githubusercontent.com/spicetify/cli/main/install.sh | sh \
                || log_warn "Spicetify install failed (you can run it manually after launching Spotify once)."
        else
            log_info "[DRY-RUN] Install spicetify-cli"
        fi
    fi
fi

# 7. Refresh font cache
if command -v fc-cache >/dev/null 2>&1; then
    log_info "Rebuilding font cache..."
    run_cmd fc-cache -fv >/dev/null 2>&1 || true
fi

# 8. Ensure XDG user directories exist
if command -v xdg-user-dirs-update >/dev/null 2>&1; then
    run_cmd xdg-user-dirs-update || true
fi

log_ok "Shell, DMS plugins, and extras setup complete!"
