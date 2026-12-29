#!/usr/bin/env bash
# =============================================================================
# Automatic 24-hour sanitized backup & push for arch-niri-dotfiles
# Triggered by systemd user timer: arch-dotfiles-backup.timer
# =============================================================================

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_DIR"

LOG_TAG="arch-dotfiles-backup"

log_msg() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

notify_user() {
    local urgency="$1"
    local title="$2"
    local body="$3"
    if command -v notify-send >/dev/null 2>&1 && [[ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ]]; then
        notify-send -u "$urgency" -a "Dotfiles Backup" "$title" "$body" 2>/dev/null || true
    fi
}

# 1. Verify git repository & remote
if [[ ! -d "$REPO_DIR/.git" ]]; then
    log_msg "ERROR: $REPO_DIR is not a git repository."
    exit 1
fi

if ! git remote get-url origin >/dev/null 2>&1; then
    log_msg "WARN: No git remote 'origin' configured; skipping push."
    exit 0
fi

# 2. Run sync.sh (copies live configs, strips secrets, runs secret audit)
log_msg "Running sync.sh..."
if ! "$REPO_DIR/sync.sh"; then
    log_msg "ERROR: sync.sh failed (possible secret detected or sync error). Aborting push."
    notify_user "critical" "Dotfiles Auto-Backup Failed" "sync.sh failed or detected a secret. Check journalctl --user -u arch-dotfiles-backup.service"
    exit 1
fi

# 3. Check if anything actually changed
if [[ -z "$(git status --porcelain)" ]]; then
    log_msg "No config changes detected. Nothing to commit or push."
    exit 0
fi

# 4. Check GitHub connectivity before committing/pushing
if ! git ls-remote --exit-code origin HEAD >/dev/null 2>&1; then
    log_msg "WARN: Cannot reach GitHub remote right now (offline or auth expired). Skipping push until next run."
    exit 0
fi

# 5. Stage, commit, rebase, and push
CHANGED_COUNT="$(git status --porcelain | wc -l | tr -d ' ')"
COMMIT_MSG="chore(auto-backup): sync dotfiles ($(date '+%Y-%m-%d %H:%M'))"

log_msg "Committing $CHANGED_COUNT changed file(s)..."
git add -A
git commit -m "$COMMIT_MSG"

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
log_msg "Pulling --rebase and pushing to origin/$BRANCH..."
if git pull --rebase --autostash origin "$BRANCH" && git push origin "$BRANCH"; then
    log_msg "OK: Pushed auto-backup ($CHANGED_COUNT file(s)) to origin/$BRANCH."
    notify_user "low" "Dotfiles Auto-Backup Complete" "Synced & pushed $CHANGED_COUNT updated file(s) to GitHub."
else
    log_msg "ERROR: git push failed."
    notify_user "normal" "Dotfiles Auto-Backup Push Failed" "Changes committed locally; check journalctl --user -u arch-dotfiles-backup.service"
    exit 1
fi
