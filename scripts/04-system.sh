#!/usr/bin/env bash
# Step 04: System Configs (/etc), User Groups, and SDDM Theme

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

log_section "Step 4/6: System Tweaks, Groups & SDDM Theme"

SYS_SRC="$REPO_DIR/system"

# 1. Magic SysRq (/etc/sysctl.d/99-sysrq.conf) — safe emergency reboot without power button
if [[ -f "$SYS_SRC/etc/sysctl.d/99-sysrq.conf" ]]; then
    log_info "Installing /etc/sysctl.d/99-sysrq.conf (Magic SysRq = 1)..."
    run_cmd sudo install -Dm644 "$SYS_SRC/etc/sysctl.d/99-sysrq.conf" /etc/sysctl.d/99-sysrq.conf
    run_cmd sudo sysctl --system >/dev/null 2>&1 || true
fi

# 2. ZRAM generator config
if [[ -f "$SYS_SRC/etc/systemd/zram-generator.conf" ]]; then
    log_info "Installing /etc/systemd/zram-generator.conf..."
    run_cmd sudo install -Dm644 "$SYS_SRC/etc/systemd/zram-generator.conf" /etc/systemd/zram-generator.conf
fi

# 3. uinput udev rule (for waydroid-gestures.py touchpad passthrough)
if [[ -f "$SYS_SRC/etc/udev/rules.d/99-uinput-waydroid.rules" ]]; then
    log_info "Installing /etc/udev/rules.d/99-uinput-waydroid.rules..."
    run_cmd sudo install -Dm644 "$SYS_SRC/etc/udev/rules.d/99-uinput-waydroid.rules" /etc/udev/rules.d/99-uinput-waydroid.rules
    run_cmd sudo udevadm control --reload-rules || true
    run_cmd sudo udevadm trigger || true
fi

# 4. Add current user to required hardware groups
log_info "Adding $USER to input, video, audio groups..."
for grp in input video audio; do
    if getent group "$grp" >/dev/null 2>&1; then
        run_cmd sudo usermod -aG "$grp" "$USER"
    fi
done

# 5. SDDM Theme (SilentSDDM with saved custom config)
if [[ -f "$SYS_SRC/etc/sddm.conf" ]]; then
    log_info "Installing SilentSDDM theme & /etc/sddm.conf..."
    if [[ "$DRY_RUN" != "1" ]]; then
        if [[ ! -d /usr/share/sddm/themes/silent-custom ]]; then
            tmp_sddm="$(mktemp -d)"
            if git clone --depth 1 https://github.com/uiriansan/SilentSDDM.git "$tmp_sddm/SilentSDDM"; then
                sudo mkdir -p /usr/share/sddm/themes/silent-custom
                sudo cp -a "$tmp_sddm/SilentSDDM/." /usr/share/sddm/themes/silent-custom/
                if [[ -f "$SYS_SRC/sddm/custom.conf" ]]; then
                    sudo install -Dm644 "$SYS_SRC/sddm/custom.conf" /usr/share/sddm/themes/silent-custom/configs/custom.conf
                    sudo sed -i 's|^ConfigFile=.*|ConfigFile=configs/custom.conf|' /usr/share/sddm/themes/silent-custom/metadata.desktop
                fi
                # Copy one of our wallpapers as SDDM background
                if [[ -f "$REPO_DIR/assets/wallpapers/space-2.jpg" ]]; then
                    sudo install -Dm644 "$REPO_DIR/assets/wallpapers/space-2.jpg" /usr/share/sddm/themes/silent-custom/backgrounds/custom.jpg
                fi
                sudo install -Dm644 "$SYS_SRC/etc/sddm.conf" /etc/sddm.conf
                log_ok "SilentSDDM configured."
            else
                log_warn "Failed to clone SilentSDDM; keeping default SDDM theme."
            fi
            rm -rf "$tmp_sddm"
        else
            log_ok "SDDM theme /usr/share/sddm/themes/silent-custom already exists."
            sudo install -Dm644 "$SYS_SRC/etc/sddm.conf" /etc/sddm.conf
        fi
    fi
fi

log_ok "System configuration complete."
