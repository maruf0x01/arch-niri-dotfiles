#!/usr/bin/env bash
# Step 03: Restore User Dotfiles, Wallpapers, Symlinks, and dconf UI Settings

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

log_section "Step 3/6: Restoring Dotfiles & Assets"

DOTFILES_SRC="$REPO_DIR/dotfiles"
ASSETS_SRC="$REPO_DIR/assets"

copy_entry() {
    local rel="$1"
    local src="$DOTFILES_SRC/$rel"
    local dst="$HOME/$rel"
    [[ -e "$src" ]] || return 0

    backup_path "$dst"
    if [[ "$DRY_RUN" == "1" ]]; then
        log_info "[DRY-RUN] Copy $src -> $dst"
        return 0
    fi

    mkdir -p "$(dirname "$dst")"
    if [[ -d "$src" ]]; then
        mkdir -p "$dst"
        cp -a "$src/." "$dst/"
        expand_home_placeholders "$dst"
    else
        cp -a "$src" "$dst"
        if grep -Iq '__HOME__' "$dst" 2>/dev/null; then
            local escaped_home
            escaped_home=$(printf '%s\n' "$HOME" | sed 's/[&/\]/\\&/g')
            sed -i "s|__HOME__|${escaped_home}|g" "$dst"
        fi
    fi
}

# 1. Home dotfiles
for f in .zshrc .p10k.zsh .bashrc .bash_profile; do
    [[ -f "$DOTFILES_SRC/$f" ]] && copy_entry "$f"
done

# 2. Local helper scripts
if [[ -d "$DOTFILES_SRC/.local/bin" ]]; then
    copy_entry ".local/bin"
    if [[ "$DRY_RUN" != "1" ]]; then
        chmod +x "$HOME/.local/bin/"* 2>/dev/null || true
    fi
fi

# 3. ~/.config directories and files
if [[ -d "$DOTFILES_SRC/.config" ]]; then
    while IFS= read -r item; do
        copy_entry ".config/$item"
    done < <(ls -A "$DOTFILES_SRC/.config")
fi

# 4. DMS state (session.json for default wallpapers)
if [[ -f "$DOTFILES_SRC/.local/state/dms/session.json" ]]; then
    copy_entry ".local/state/dms/session.json"
fi

# 5. Compatibility symlinks used by DMS & DankSearch
log_info "Creating DMS compatibility symlinks..."
if [[ "$DRY_RUN" != "1" ]]; then
    mkdir -p "$HOME/.config" "$HOME/.local/state"
    [[ -e "$HOME/.config/DankMaterialShell" && ! -L "$HOME/.config/DankMaterialShell" ]] && backup_path "$HOME/.config/DankMaterialShell" && rm -rf "$HOME/.config/DankMaterialShell"
    ln -sfn dms "$HOME/.config/DankMaterialShell"

    [[ -e "$HOME/.config/danksearch" && ! -L "$HOME/.config/danksearch" ]] && backup_path "$HOME/.config/danksearch" && rm -rf "$HOME/.config/danksearch"
    ln -sfn dsearch "$HOME/.config/danksearch"

    [[ -e "$HOME/.local/state/DankMaterialShell" && ! -L "$HOME/.local/state/DankMaterialShell" ]] && backup_path "$HOME/.local/state/DankMaterialShell" && rm -rf "$HOME/.local/state/DankMaterialShell"
    ln -sfn dms "$HOME/.local/state/DankMaterialShell"
fi

# 6. Restore Wallpapers
if [[ -d "$ASSETS_SRC/wallpapers" ]]; then
    log_info "Restoring default active wallpapers to ~/Pictures/Wallpaper/..."
    run_cmd mkdir -p "$HOME/Pictures/Wallpaper"
    if [[ "$DRY_RUN" != "1" ]]; then
        cp -an "$ASSETS_SRC/wallpapers/." "$HOME/Pictures/Wallpaper/"
    fi
fi

# 6b. Optional: Download full Wallpaper & Live Wallpaper packs from GitHub Release
INSTALL_WALLPAPER_PACK="${INSTALL_WALLPAPER_PACK:-0}"
WP_RELEASE_API="${WP_RELEASE_API:-https://api.github.com/repos/maruf0x01/arch-niri-dotfiles/releases/tags/wallpapers-v1}"

if [[ "$INSTALL_WALLPAPER_PACK" == "1" ]]; then
    log_info "Downloading full Wallpaper & Live Wallpaper packs from GitHub Release (wallpapers-v1)..."
    run_cmd mkdir -p "$HOME/Pictures"
    if [[ "$DRY_RUN" == "1" ]]; then
        log_info "[DRY-RUN] Fetch all .tar assets from $WP_RELEASE_API -> extract into $HOME/Pictures/"
    else
        mapfile -t asset_urls < <(curl -fsSL "$WP_RELEASE_API" | jq -r '.assets[] | select(.name | endswith(".tar")) | .browser_download_url' 2>/dev/null || true)
        if [[ ${#asset_urls[@]} -eq 0 ]]; then
            log_warn "Could not list assets from $WP_RELEASE_API (offline or release unavailable)."
        else
            for url in "${asset_urls[@]}"; do
                name="$(basename "$url")"
                log_info "Fetching & extracting ${name} -> ~/Pictures/ ..."
                if curl -fL --progress-bar "$url" | tar -xf - -C "$HOME/Pictures"; then
                    log_ok "Extracted ${name}."
                else
                    log_warn "Failed to download/extract ${name}. Retry manually: curl -fL \"$url\" | tar -xf - -C ~/Pictures"
                fi
            done
        fi
    fi
fi

# 7. Restore clean UI dconf settings (GTK dark mode, Nautilus, cursor, file chooser)
if [[ -f "$DOTFILES_SRC/dconf/ui-settings.ini" ]] && command -v dconf >/dev/null 2>&1; then
    log_info "Applying clean GTK/Nautilus UI dconf settings..."
    if [[ "$DRY_RUN" != "1" ]]; then
        # Works in both TTY (with dbus-run-session) and active desktop sessions
        if [[ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ]]; then
            dconf load / < "$DOTFILES_SRC/dconf/ui-settings.ini" || log_warn "Could not load dconf settings."
        elif command -v dbus-run-session >/dev/null 2>&1; then
            dbus-run-session -- dconf load / < "$DOTFILES_SRC/dconf/ui-settings.ini" || log_warn "Could not load dconf settings in TTY."
        fi
    fi
fi

log_ok "Dotfiles restored! (Any previous configs backed up to $BACKUP_DIR)"
