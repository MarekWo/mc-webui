#!/bin/bash
#
# mc-webui update script
# Updates the application from Git and rebuilds Docker containers
#
# Usage:
#   ./scripts/update.sh          # Run from mc-webui directory
#   mcupdate                     # If alias is configured (see README)
#

set -e  # Exit on error

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# Print colored status messages
info() { echo -e "${BLUE}[INFO]${NC} $1"; }
success() { echo -e "${GREEN}[OK]${NC} $1"; }
warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
error() { echo -e "${RED}[ERROR]${NC} $1"; exit 1; }

# Determine mc-webui directory
if [ -f "docker-compose.yml" ] && [ -d "app" ]; then
    MCWEBUI_DIR="$(pwd)"
elif [ -n "$MCWEBUI_DIR" ] && [ -d "$MCWEBUI_DIR" ]; then
    cd "$MCWEBUI_DIR"
elif [ -d "$HOME/mc-webui" ]; then
    MCWEBUI_DIR="$HOME/mc-webui"
    cd "$MCWEBUI_DIR"
else
    error "Cannot find mc-webui directory. Run from mc-webui folder or set MCWEBUI_DIR environment variable."
fi

info "Updating mc-webui in: $MCWEBUI_DIR"
echo ""

# One update at a time. The lock is also what keeps a scheduled restart of the
# update webhook (restart-when-idle.sh) from killing an update that is running.
# It sits on the directory itself, so root and the user share it and there is
# no lock file to own or clean up.
if command -v flock > /dev/null 2>&1 && exec 9< "$MCWEBUI_DIR"; then
    if ! flock -n 9; then
        info "Another update is running - waiting for it to finish..."
        flock -w 120 9 || error "Another update is still running, try again later"
    fi
fi

# Who owns the checkout. The update webhook (scripts/updater) is a root
# service, so the web UI's Update button runs this script as root. A git pull
# as root leaves root-owned objects in .git, and the owner's next `mcupdate`
# then fails with "insufficient permission for adding an object". So git and
# the version freeze run as the owner, and anything an older run left to root
# goes back to the owner first. Docker stays with root.
OWNER="$(stat -c %U "$MCWEBUI_DIR/.git" 2> /dev/null || echo root)"

as_owner() {
    if [ "$EUID" -ne 0 ] || [ "$OWNER" == "root" ]; then
        "$@"
    elif command -v runuser > /dev/null 2>&1; then
        runuser -u "$OWNER" -- "$@"
    else
        "$@"    # repair_ownership below hands it back afterwards
    fi
}

# Paths (NUL-separated on stdin) that are not the owner's go back to it.
give_back() {
    local path
    while IFS= read -r -d '' path; do
        [ -e "$path" ] || [ -L "$path" ] || continue
        [ "$(stat -c %U "$path")" == "$OWNER" ] || chown -h "$OWNER": "$path" || return 1
    done
}

# .git, the tracked files and folders, and the frozen version - not data/
# or anything else ignored, which the containers may own on purpose.
repair_ownership() {
    find .git ! -user "$OWNER" -print0 | give_back
    {
        git ls-files -z
        git ls-tree -r -d -z --name-only HEAD
        printf 'app/version_frozen.py\0'
    } 2> /dev/null | give_back
}

if [ "$EUID" -eq 0 ] && [ "$OWNER" != "root" ]; then
    repair_ownership || warn "Could not give $MCWEBUI_DIR back to $OWNER"
elif [ "$EUID" -ne 0 ] && [ -n "$(find .git ! -user "$(id -un)" -print -quit 2> /dev/null)" ]; then
    # Left behind by an older Update button run: git cannot write there.
    if sudo -n true 2> /dev/null && sudo -n chown -R "$(id -un):" .git; then
        success "Gave .git back to $(id -un) (an Update button run had left files to root)"
    else
        warn "Some files in .git belong to another user (an older Update button run)."
        warn "If the pull fails, fix it once with: sudo chown -R $(id -un): $MCWEBUI_DIR/.git"
    fi
fi

# Step 1: Git pull
info "Pulling latest changes from Git..."
BEFORE_HEAD="$(git rev-parse HEAD 2>/dev/null || echo unknown)"
# Force HTTP/1.1 for the pull. GitHub's HTTP/2 edge rejects the anonymous
# git-upload-pack POST sent by older git/libcurl (e.g. Debian bookworm's
# git 2.39 + libcurl 7.88) with a 401, which git reports as a credential
# prompt - "Username for 'https://github.com'" - even on this public repo.
# GIT_TERMINAL_PROMPT=0 turns any auth failure into an error instead of
# leaving the script waiting on stdin forever.
# 9<&-: git may leave a background gc running, which must not hold the lock.
if as_owner env GIT_TERMINAL_PROMPT=0 git -c http.version=HTTP/1.1 pull 9<&-; then
    success "Git pull completed"
else
    error "Git pull failed"
fi
AFTER_HEAD="$(git rev-parse HEAD 2>/dev/null || echo unknown)"
if [ "$BEFORE_HEAD" == "$AFTER_HEAD" ]; then
    CHANGED=false
    warn "Already on the newest commit - rebuilding anyway to be sure."
else
    CHANGED=true
fi
echo ""

# Step 2: Freeze version
info "Freezing version..."
if as_owner python3 -m app.version freeze; then
    success "Version frozen"
else
    warn "Version freeze failed (non-critical, continuing...)"
fi
if [ "$EUID" -eq 0 ] && [ "$OWNER" != "root" ]; then
    repair_ownership || warn "Could not give $MCWEBUI_DIR back to $OWNER"
fi
echo ""

# Step 3: Rebuild and restart containers
info "Rebuilding and restarting Docker containers..."
if docker compose up -d --build; then
    success "Containers rebuilt and started"
else
    error "Docker compose failed"
fi
echo ""

# Step 4: Show status
info "Container status:"
docker compose ps
echo ""

# Step 5: Show version
if command -v curl &> /dev/null; then
    sleep 2  # Wait for container to start
    # The port the container uses: this script does not read .env
    PORT=$(docker exec mc-webui printenv FLASK_PORT 2>/dev/null)
    VERSION=$(curl -s "http://localhost:${PORT:-5000}/api/version" 2>/dev/null | grep -o '"version":"[^"]*"' | cut -d'"' -f4)
    if [ -n "$VERSION" ]; then
        success "mc-webui updated to version: $VERSION"
    else
        warn "Could not fetch version (container may still be starting)"
    fi
fi

# Step 6: Restart the update webhook when it is older than the checkout
#
# The webhook (scripts/updater/updater.py) runs as a systemd service straight
# from this checkout. git pull replaces the file, but the service keeps running
# the code it started with, so a fix to the webhook would never take effect.
# The running version (from /health) is compared with the one in the file.
restart_stale_updater() {
    local service="mc-webui-updater"
    local file="$MCWEBUI_DIR/scripts/updater/updater.py"
    local want have

    [ -f "$file" ] || return 0
    command -v systemctl > /dev/null 2>&1 || return 0
    systemctl is-active --quiet "$service" 2> /dev/null || return 0
    # Only a service that runs this very file. A standalone install under
    # /opt/mc-webui-updater is refreshed by its installer, not from here.
    systemctl cat "$service" 2> /dev/null | grep -qF "$file" || return 0

    # 3.0: without a token file the webhook refuses every update. Only the
    # installer writes one (it also rewrites the service file).
    if ! systemctl cat "$service" 2> /dev/null | grep -q 'UPDATER_TOKEN_FILE='; then
        warn "The update webhook has no token (new in 3.0): the Update button stays off until you run"
        warn "  sudo $MCWEBUI_DIR/scripts/updater/install.sh"
    fi

    want="$(grep -m1 -E '^UPDATER_VERSION *= *[0-9]+' "$file" | grep -oE '[0-9]+' | head -n1)"
    [ -n "$want" ] || return 0
    have="$(python3 -c "
import json, urllib.request
try:
    print(json.load(urllib.request.urlopen('http://127.0.0.1:5050/health', timeout=3)).get('updater_version') or '')
except Exception:
    print('unreachable')
" 2> /dev/null)"
    # No answer says nothing about the version; leave the service alone.
    [ "$have" != "unreachable" ] || return 0
    [ "$want" != "$have" ] || return 0

    info "Update webhook is out of date (running: ${have:-1}, installed: $want) - restarting it..."
    if [ "$EUID" -eq 0 ]; then
        # Delayed and detached: when the webhook itself started this script, a
        # plain restart would kill the script along with it, and the web UI
        # still has to read this run's result from the old process. It also
        # waits for any other update to finish. The fixed unit name keeps a
        # second run from scheduling a second restart.
        local unit="$service-restart"
        if systemctl is-active --quiet "$unit" 2> /dev/null; then
            success "Update webhook restart is already scheduled"
        elif ! command -v flock > /dev/null 2>&1; then
            warn "Restart it to finish the update: sudo systemctl restart $service"
        elif systemd-run --quiet --collect --unit="$unit" /bin/bash \
                "$MCWEBUI_DIR/scripts/updater/restart-when-idle.sh" \
                "$MCWEBUI_DIR" "$service" 2> /dev/null; then
            success "Update webhook will restart in about 45 seconds"
        else
            warn "Could not schedule the restart. Run: sudo systemctl restart $service"
        fi
    elif sudo -n true 2> /dev/null; then
        if sudo -n systemctl restart "$service"; then
            success "Update webhook restarted"
        else
            warn "Restart failed. Run: sudo systemctl restart $service"
        fi
    else
        warn "Restart it to finish the update: sudo systemctl restart $service"
    fi
}
restart_stale_updater || true

echo ""
if [ "$CHANGED" == "true" ]; then
    echo -e "${GREEN}Update complete!${NC}"
else
    echo -e "${YELLOW}Nothing new was pulled - already on the newest commit.${NC}"
fi

# Machine-readable result for the updater webhook - keep this the last line.
# Only when stdout is not a terminal: the webhook captures output through a
# pipe, while a human running this by hand has already read the same thing in
# plain words just above and does not need the marker in their terminal.
if [ ! -t 1 ]; then
    if [ "$CHANGED" == "true" ]; then
        echo "MC_UPDATE_RESULT=updated"
    else
        echo "MC_UPDATE_RESULT=no_change"
    fi
fi
