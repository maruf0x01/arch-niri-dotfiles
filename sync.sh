#!/usr/bin/env bash
# =============================================================================
# Sync live system configs -> this GitHub dotfiles repository (sanitized!)
# Run ./sync.sh whenever you tweak your setup and want to update your backup.
# =============================================================================

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export REPO_DIR

# shellcheck source=scripts/lib.sh
source "$REPO_DIR/scripts/lib.sh"

log_section "Syncing Current Arch + Niri + DMS Setup -> Repo"

DOT="$REPO_DIR/dotfiles"
SYS="$REPO_DIR/system"
ASSETS="$REPO_DIR/assets"

# Refresh DMS plugins.lock.json from live plugins if dms CLI is present
if command -v dms >/dev/null 2>&1; then
    log_info "Updating ~/.config/dms/plugins.lock.json via 'dms plugins lock'..."
    dms plugins lock >/dev/null 2>&1 || log_warn "dms plugins lock skipped."
fi

# Clean staging dirs before fresh copy
rm -rf "$DOT" "$SYS"
mkdir -p "$DOT/.config" "$DOT/.local/bin" "$DOT/.local/state/dms" "$DOT/dconf" \
         "$SYS/etc/sysctl.d" "$SYS/etc/systemd" "$SYS/etc/udev/rules.d" "$SYS/sddm" \
         "$ASSETS/wallpapers"

# Helper: copy directory excluding backups, caches, and .git
copy_cfg_dir() {
    local rel="$1"
    local src="$HOME/.config/$rel"
    local dst="$DOT/.config/$rel"
    [[ -d "$src" ]] || return 0
    mkdir -p "$dst"
    rsync -a --delete \
        --exclude='*.backup*' \
        --exclude='*.bak' \
        --exclude='.git' \
        --exclude='.cache' \
        --exclude='__pycache__' \
        --exclude='*.log' \
        "$src/" "$dst/"
}

copy_cfg_file() {
    local rel="$1"
    local src="$HOME/.config/$rel"
    [[ -f "$src" ]] || return 0
    mkdir -p "$(dirname "$DOT/.config/$rel")"
    cp -a "$src" "$DOT/.config/$rel"
}

# 1. Home dotfiles
for f in .zshrc .p10k.zsh .bashrc .bash_profile; do
    [[ -f "$HOME/$f" ]] && cp -a "$HOME/$f" "$DOT/$f"
done

# 2. Local helper scripts (only clean text scripts, never huge binaries)
for f in ghostty-start waydroid-gestures.py dotfiles-auto-backup; do
    [[ -f "$HOME/.local/bin/$f" ]] && cp -a "$HOME/.local/bin/$f" "$DOT/.local/bin/$f"
done

# 3. Core Niri + DMS configs (DMS excluding 179MB plugins/ dir — restored via plugins.lock.json!)
copy_cfg_dir "niri"
if [[ -d "$HOME/.config/dms" ]]; then
    mkdir -p "$DOT/.config/dms"
    rsync -a --delete \
        --exclude='plugins/' \
        --exclude='*.backup*' \
        --exclude='*.bak' \
        --exclude='.changelog-*' \
        --exclude='.firstlaunch' \
        "$HOME/.config/dms/" "$DOT/.config/dms/"
fi

# 4. Companion DMS & Desktop configs
for d in dankcal dsearch dgop ghostty kitty alacritty fish nvim btop cava \
         gtk-3.0 gtk-4.0 qt6ct fontconfig waypaper guvcview2 environment.d autostart; do
    copy_cfg_dir "$d"
done
# Remove noisy runtime fish_variables if copied
rm -f "$DOT/.config/fish/fish_variables"

# 5. Selected app configs (strict allowlist — NO tokens/credentials!)
# Spicetify (config only — marketplace theme installed via spicetify)
copy_cfg_file "spicetify/config-xpui.ini"
# Spotatui (config.yml ONLY — NEVER client.yml or history!)
copy_cfg_file "spotatui/config.yml"
# Vencord themes only
if [[ -d "$HOME/.config/Vencord/themes" ]]; then
    mkdir -p "$DOT/.config/Vencord/themes"
    rsync -a "$HOME/.config/Vencord/themes/" "$DOT/.config/Vencord/themes/"
fi
# Pinta settings & palette only
copy_cfg_file "Pinta/settings.xml"
copy_cfg_file "Pinta/palette.txt"
# Custom systemd user units (excluding Hyprland unit)
for u in remove-waydroid-desktop.service Universal-Mpris-LyricServer.service \
         arch-dotfiles-backup.service arch-dotfiles-backup.timer; do
    copy_cfg_file "systemd/user/$u"
done

# 6. Top-level ~/.config files
for f in mimeapps.list user-dirs.dirs xdg-terminals.list spotify-flags.conf \
         pavucontrol.ini kdeglobals dolphinrc QtProject.conf; do
    copy_cfg_file "$f"
done

# 7. DMS session.json (wallpaper state)
[[ -f "$HOME/.local/state/dms/session.json" ]] && \
    cp -a "$HOME/.local/state/dms/session.json" "$DOT/.local/state/dms/session.json"

# 8. Active wallpapers (copy only if not already present)
for wp in "full-moon-forest-night-dark-starry-sky-5k-8k-7952x5304-1684.jpg" "space-2.jpg"; do
    if [[ -f "$HOME/Pictures/Wallpaper/$wp" ]]; then
        cp -a "$HOME/Pictures/Wallpaper/$wp" "$ASSETS/wallpapers/$wp"
    fi
done

# 9. Clean UI-only dconf export (NO Bluetooth MACs or Wi-Fi UUIDs!)
if command -v dconf >/dev/null 2>&1; then
    {
        for path in /org/gnome/desktop/interface/ /org/gnome/nautilus/ /org/gnome/Loupe/ /org/gtk/; do
            dump="$(dconf dump "$path" 2>/dev/null || true)"
            if [[ -n "$dump" ]]; then
                prefix="${path#/}"
                prefix="${prefix%/}"
                echo "$dump" | sed "s|^\[|[$prefix/|g; s|\[$prefix/\]|[$prefix]|g"
                echo
            fi
        done
    } > "$DOT/dconf/ui-settings.ini"
fi

# 10. System /etc configs
[[ -f /etc/sysctl.d/99-sysrq.conf ]] && cp -a /etc/sysctl.d/99-sysrq.conf "$SYS/etc/sysctl.d/99-sysrq.conf"
[[ -f /etc/systemd/zram-generator.conf ]] && cp -a /etc/systemd/zram-generator.conf "$SYS/etc/systemd/zram-generator.conf"
[[ -f /etc/udev/rules.d/99-uinput-waydroid.rules ]] && cp -a /etc/udev/rules.d/99-uinput-waydroid.rules "$SYS/etc/udev/rules.d/99-uinput-waydroid.rules"

# SDDM config (portable SilentSDDM path)
cat > "$SYS/etc/sddm.conf" <<'EOF'
[Theme]
Current=silent-custom

[General]
InputMethod=qtvirtualkeyboard
GreeterEnvironment=QML2_IMPORT_PATH=/usr/share/sddm/themes/silent-custom/components/,QT_IM_MODULE=qtvirtualkeyboard
EOF

if [[ -f /usr/share/sddm/themes/ml4w/configs/ml4w.conf ]]; then
    sed 's/ml4w\.jpg/custom.jpg/g' /usr/share/sddm/themes/ml4w/configs/ml4w.conf > "$SYS/sddm/custom.conf"
fi

# =============================================================================
# 11. SANITIZATION: Strip secrets & templatize $HOME -> __HOME__
# =============================================================================
log_info "Sanitizing secrets and replacing $HOME with __HOME__..."

# Redact musixmatchToken anywhere in DMS JSON configs
while IFS= read -r -d '' jf; do
    sed -i -E 's/("musixmatchToken"[[:space:]]*:[[:space:]]*)"[^"]*"/\1""/g' "$jf"
done < <(find "$DOT/.config/dms" -type f -name '*.json' -print0 2>/dev/null)

# Redact Spotatui sync_token / subsonic_password if present
if [[ -f "$DOT/.config/spotatui/config.yml" ]]; then
    sed -i -E 's/^([[:space:]]*sync_token[[:space:]]*:[[:space:]]*).*/\1null/' "$DOT/.config/spotatui/config.yml"
    sed -i -E 's/^([[:space:]]*subsonic_password[[:space:]]*:[[:space:]]*).*/\1null/' "$DOT/.config/spotatui/config.yml"
fi

# Clean duplicate PATH lines & hardcoded home in .zshrc
if [[ -f "$DOT/.zshrc" ]]; then
    sed -i "s|$HOME|\$HOME|g" "$DOT/.zshrc"
fi

# Replace hardcoded $HOME in systemd user units with %h
while IFS= read -r -d '' uf; do
    sed -i "s|$HOME|%h|g" "$uf"
done < <(find "$DOT/.config/systemd" -type f -print0 2>/dev/null)

# Replace hardcoded $HOME in all remaining text files under dotfiles/ with __HOME__
escaped_home=$(printf '%s\n' "$HOME" | sed 's/[&/\]/\\&/g')
while IFS= read -r -d '' tf; do
    if grep -Iq "$HOME" "$tf" 2>/dev/null; then
        sed -i "s|${escaped_home}|__HOME__|g" "$tf"
    fi
done < <(find "$DOT" -type f -print0 2>/dev/null)

# =============================================================================
# 12. SECRET AUDIT CHECK
# =============================================================================
log_info "Running automated secret scan..."
if grep -rnE "(musixmatchToken\"[[:space:]]*:[[:space:]]*\"[^\"]+\"|spt_live_[A-Za-z0-9]+|ghp_[A-Za-z0-9]{20,}|github_pat_|sk-[A-Za-z0-9]{20,}|BEGIN (RSA|OPENSSH|EC) PRIVATE KEY|client_secret[[:space:]]*:[[:space:]]*[^'\"[:space:]])" "$DOT" "$SYS" 2>/dev/null; then
    log_err "Potential secret detected above! Review before committing."
    exit 1
fi

log_ok "Sync & secret audit complete!"
log_info "Review changes with: git status && git diff --stat"
