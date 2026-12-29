#!/usr/bin/env bash
# Step 05: Enable System & User systemd Services

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

INSTALL_OPTIONAL="${INSTALL_OPTIONAL:-1}"

log_section "Step 5/6: Enabling System & User Services"

enable_sys_svc() {
    local svc="$1"
    if systemctl list-unit-files "$svc" --no-legend 2>/dev/null | grep -q "$svc" || [[ "$DRY_RUN" == "1" ]]; then
        log_info "Enabling system service: $svc"
        run_cmd sudo systemctl enable "$svc" || log_warn "Could not enable $svc"
    else
        log_warn "System service not installed, skipping: $svc"
    fi
}

enable_user_svc() {
    local svc="$1"
    if systemctl --user list-unit-files "$svc" --no-legend 2>/dev/null | grep -q "$svc" || [[ "$DRY_RUN" == "1" ]]; then
        log_info "Enabling user service: $svc"
        run_cmd systemctl --user enable "$svc" || log_warn "Could not enable user service: $svc"
    else
        log_warn "User service not installed, skipping: $svc"
    fi
}

# Core system services
CORE_SYS_SERVICES=(
    NetworkManager.service
    bluetooth.service
    sddm.service
    power-profiles-daemon.service
    systemd-timesyncd.service
)

for svc in "${CORE_SYS_SERVICES[@]}"; do
    enable_sys_svc "$svc"
done

# Optional system services
if [[ "$INSTALL_OPTIONAL" == "1" ]]; then
    OPT_SYS_SERVICES=(
        cups.service
        cups.socket
        vnstat.service
        waydroid-container.service
    )
    for svc in "${OPT_SYS_SERVICES[@]}"; do
        enable_sys_svc "$svc"
    done
fi

# Reload user daemon so copied custom user units are recognized
run_cmd systemctl --user daemon-reload || true

# Core user services
CORE_USER_SERVICES=(
    dms.service
    pipewire.socket
    pipewire-pulse.socket
    wireplumber.service
    gnome-keyring-daemon.socket
    xdg-user-dirs.service
    arch-dotfiles-backup.timer
)

for svc in "${CORE_USER_SERVICES[@]}"; do
    enable_user_svc "$svc"
done

# Optional user services
if [[ "$INSTALL_OPTIONAL" == "1" ]]; then
    OPT_USER_SERVICES=(
        remove-waydroid-desktop.service
        Universal-Mpris-LyricServer.service
    )
    for svc in "${OPT_USER_SERVICES[@]}"; do
        enable_user_svc "$svc"
    done
fi

# Ensure niri starts DMS cleanly
if [[ "$DRY_RUN" != "1" ]]; then
    mkdir -p "$HOME/.config/systemd/user/niri.service.wants"
    if [[ -f /usr/lib/systemd/user/dms.service ]]; then
        ln -sfn /usr/lib/systemd/user/dms.service "$HOME/.config/systemd/user/niri.service.wants/dms.service"
    fi
fi

log_ok "System & user services enabled."
