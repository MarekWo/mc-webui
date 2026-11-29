#!/bin/bash
#
# mc-webui Update Webhook Installer
#
# This script installs the update webhook service that allows
# remote updates from the mc-webui GUI.
#
# Two ways to run it:
#
#   From a git checkout:
#     sudo ./install.sh
#
#   Without the repository (Docker Hub installations) - run this from the
#   folder holding your docker-compose.yml, it downloads what it needs:
#     curl -fsSL https://raw.githubusercontent.com/MarekWo/mc-webui/main/scripts/updater/install.sh | sudo bash
#
# Uninstall:
#     sudo ./install.sh --uninstall
#     curl -fsSL <same url> | sudo bash -s -- --uninstall
#
# New token (the old one stops working at once):
#     sudo ./install.sh --rotate-token
#
# Since 3.0 the service needs a shared token. This script writes it to
# <mc-webui data dir>/server/updater.token (mode 0600), where the mc-webui
# container reads it; re-running keeps the existing token.
#
# Environment:
#   MCWEBUI_DIR - your mc-webui folder, if it cannot be found automatically
#   MC_DATA_DIR - the folder mounted as /data in the container, if it is not
#                 found automatically (container mount, MC_CONFIG_DIR in .env,
#                 ./data)
#   MC_BRANCH   - branch to download from in standalone mode (default: main)
#   MC_RAW_BASE - download from somewhere else entirely (fork or mirror)
#

set -e

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

info() { echo -e "${GREEN}[INFO]${NC} $1"; }
warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
error() { echo -e "${RED}[ERROR]${NC} $1"; exit 1; }

# Check if running as root
if [ "$EUID" -ne 0 ]; then
    error "Please run as root: sudo $0"
fi

SERVICE_NAME="mc-webui-updater"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
STANDALONE_DIR="/opt/mc-webui-updater"
MC_BRANCH="${MC_BRANCH:-main}"
# MC_RAW_BASE lets a fork, a mirror, or a test run point the download
# somewhere other than this repository.
RAW_BASE="${MC_RAW_BASE:-https://raw.githubusercontent.com/MarekWo/mc-webui/${MC_BRANCH}/scripts/updater}"

# Uninstall
if [ "$1" == "--uninstall" ]; then
    info "Uninstalling ${SERVICE_NAME}..."

    if systemctl is-active --quiet "$SERVICE_NAME"; then
        systemctl stop "$SERVICE_NAME"
        info "Service stopped"
    fi

    if systemctl is-enabled --quiet "$SERVICE_NAME" 2>/dev/null; then
        systemctl disable "$SERVICE_NAME"
        info "Service disabled"
    fi

    if [ -f "$SERVICE_FILE" ]; then
        rm "$SERVICE_FILE"
        systemctl daemon-reload
        info "Service file removed"
    fi

    # Only ever created by a standalone install, so it is safe to remove.
    # A repository install keeps its scripts where the checkout has them.
    if [ -d "$STANDALONE_DIR" ]; then
        rm -rf "$STANDALONE_DIR"
        info "Removed $STANDALONE_DIR"
    fi

    echo -e "${GREEN}Uninstallation complete!${NC}"
    exit 0
fi

# ---------------------------------------------------------------------------
# Where are we running from, and what are we updating?
# ---------------------------------------------------------------------------

# Piped through bash (curl | sudo bash) leaves BASH_SOURCE pointing at stdin,
# so the presence of updater.py next to us is what tells the two apart.
SELF_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

# Find the folder holding docker-compose.yml - that is the mc-webui instance
find_instance_dir() {
    local candidates=("$@")
    local d
    for d in "${candidates[@]}"; do
        [ -n "$d" ] || continue
        if [ -f "$d/docker-compose.yml" ] || [ -f "$d/docker-compose.yaml" ]; then
            (cd "$d" && pwd)
            return 0
        fi
    done
    return 1
}

fetch() {  # fetch <url> <destination>
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$1" -o "$2"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$2" "$1"
    else
        error "Neither curl nor wget is available - cannot download $1"
    fi
}

if [ -n "$SELF_DIR" ] && [ -f "$SELF_DIR/updater.py" ]; then
    # Repository install: run the scripts straight out of the checkout, so
    # they stay in step with the rest of the code on every git pull.
    INSTALL_MODE="repository"
    SCRIPT_DIR="$SELF_DIR"
    MCWEBUI_DIR="$(dirname "$(dirname "$SCRIPT_DIR")")"
else
    INSTALL_MODE="standalone"
    SCRIPT_DIR="$STANDALONE_DIR"

    # $HOME is root's under sudo, so the invoking user's home is the one worth
    # looking in - that is where the README tells people to put mc-webui.
    SUDO_HOME=""
    if [ -n "${SUDO_USER:-}" ]; then
        SUDO_HOME="$(getent passwd "$SUDO_USER" | cut -d: -f6)"
    fi

    MCWEBUI_DIR="$(find_instance_dir \
        "${MCWEBUI_DIR:-}" \
        "$(pwd)" \
        "${SUDO_HOME:+$SUDO_HOME/mc-webui}" \
        "$HOME/mc-webui" \
        "/opt/mc-webui")" || error \
        "Cannot find your mc-webui folder (no docker-compose.yml). Run this from that folder, or set MCWEBUI_DIR=/path/to/mc-webui."
fi

# ---------------------------------------------------------------------------
# The shared token (3.0): in the data directory the container mounts as /data
# ---------------------------------------------------------------------------

resolve_data_dir() {
    if [ -n "${MC_DATA_DIR:-}" ]; then
        echo "$MC_DATA_DIR"; return 0
    fi
    if command -v docker >/dev/null 2>&1; then
        local mounted
        mounted="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' mc-webui 2>/dev/null || true)"
        if [ -n "$mounted" ]; then
            echo "$mounted"; return 0
        fi
    fi
    local from_env=""
    if [ -f "$MCWEBUI_DIR/.env" ]; then
        from_env="$(grep -E '^[[:space:]]*MC_CONFIG_DIR=' "$MCWEBUI_DIR/.env" | tail -1 | cut -d= -f2-)"
        from_env="${from_env%%#*}"                    # inline comment
        from_env="$(echo "$from_env" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e "s/^[\"']//" -e "s/[\"']$//")"
    fi
    if [ -n "$from_env" ]; then
        case "$from_env" in
            /*) echo "$from_env" ;;
            *)  echo "$MCWEBUI_DIR/$from_env" ;;
        esac
        return 0
    fi
    echo "$MCWEBUI_DIR/data"
}

DATA_DIR="$(resolve_data_dir)"
TOKEN_FILE="$DATA_DIR/server/updater.token"

ensure_token() {  # ensure_token [rotate]
    mkdir -p "$DATA_DIR/server"
    local current=""
    [ -f "$TOKEN_FILE" ] && current="$(tr -d '[:space:]' < "$TOKEN_FILE")"
    if [ "${1:-}" != "rotate" ] && [ ${#current} -ge 32 ]; then
        info "  Keeping the existing token: $TOKEN_FILE"
        return 0
    fi
    # The directory belongs to the container: create the file exclusively,
    # never through a symlink, then rename it into place (same directory).
    python3 - "$DATA_DIR/server" <<'PYEOF' || error "Could not write the updater token"
import os, secrets, sys
d = sys.argv[1]
tmp = os.path.join(d, '.updater.token.%s' % secrets.token_hex(8))
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, 'w') as f:
    f.write(secrets.token_hex(32) + '\n')
os.rename(tmp, os.path.join(d, 'updater.token'))
PYEOF
    info "  Wrote a new token: $TOKEN_FILE"
}

if [ "$1" == "--rotate-token" ]; then
    ensure_token rotate
    info "Token rotated. mc-webui reads it on its next call; nothing to restart."
    exit 0
fi

# Install
info "Installing ${SERVICE_NAME}..."
info "  Install mode: $INSTALL_MODE"
info "  mc-webui directory: $MCWEBUI_DIR"
info "  mc-webui data directory: $DATA_DIR"
ensure_token

if [ "$INSTALL_MODE" == "standalone" ]; then
    info "  Downloading from branch: $MC_BRANCH"
    mkdir -p "$SCRIPT_DIR"

    # Into a temp file first, so a failed download cannot truncate a working
    # install of the service that is running right now.
    for f in updater.py update-image.sh; do
        tmp="$(mktemp)"
        fetch "$RAW_BASE/$f" "$tmp" || error "Failed to download $f from $RAW_BASE"
        [ -s "$tmp" ] || error "Downloaded $f is empty"
        mv "$tmp" "$SCRIPT_DIR/$f"
        chmod 644 "$SCRIPT_DIR/$f"
        info "  Downloaded $f"
    done
    chmod +x "$SCRIPT_DIR/update-image.sh"
fi

# Check if updater.py exists
if [ ! -f "$SCRIPT_DIR/updater.py" ]; then
    error "updater.py not found in $SCRIPT_DIR"
fi

# Sanity-check that there is something here to update at all
if [ ! -d "$MCWEBUI_DIR/.git" ] \
   && [ ! -f "$MCWEBUI_DIR/docker-compose.yml" ] \
   && [ ! -f "$MCWEBUI_DIR/docker-compose.yaml" ]; then
    error "$MCWEBUI_DIR is neither a git checkout nor a docker-compose folder"
fi

# Configure git safe.directory for root (required since service runs as root).
# Only relevant to a checkout - a Docker Hub install has no repository.
if [ -d "$MCWEBUI_DIR/.git" ]; then
    info "Configuring git safe.directory..."
    git config --global --add safe.directory "$MCWEBUI_DIR" 2>/dev/null || true
fi

# Create service file with correct paths
info "Creating systemd service file..."
cat > "$SERVICE_FILE" << EOF
[Unit]
Description=mc-webui Update Webhook Server
Documentation=https://github.com/MarekWo/mc-webui
After=network.target docker.service

[Service]
Type=simple
User=root
Environment=MCWEBUI_DIR=${MCWEBUI_DIR}
Environment="UPDATER_TOKEN_FILE=${TOKEN_FILE}"
ExecStart=/usr/bin/python3 -u ${SCRIPT_DIR}/updater.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

info "Reloading systemd..."
systemctl daemon-reload

info "Enabling service..."
systemctl enable "$SERVICE_NAME"

# restart, not start: re-running the installer is how you upgrade a
# standalone install, and a running service would otherwise keep the old code
info "Starting service..."
systemctl restart "$SERVICE_NAME"

# Wait a moment for service to start
sleep 2

# Check if service is running
if systemctl is-active --quiet "$SERVICE_NAME"; then
    info "Service is running!"

    # Test health endpoint
    if command -v curl &> /dev/null; then
        # The header comes from a file, so the token never shows in `ps`.
        HDR="$(umask 077 && mktemp)"
        printf 'Authorization: Bearer %s\n' "$(tr -d '[:space:]' < "$TOKEN_FILE")" > "$HDR"
        HEALTH=$(curl -s -H @"$HDR" http://127.0.0.1:5050/health 2>/dev/null || echo "")
        rm -f "$HDR"
        if echo "$HEALTH" | grep -q '"authorized": *true'; then
            info "Health check passed (token accepted)!"
            # Which update path did it settle on? Worth showing - it is the
            # difference between "git pull + rebuild" and "docker compose pull".
            DETECTED=$(echo "$HEALTH" | grep -o '"mode": *"[^"]*"' | cut -d'"' -f4)
            [ -n "$DETECTED" ] && info "Detected update mode: $DETECTED"
        elif echo "$HEALTH" | grep -q '"status": *"ok"'; then
            warn "The service answers but did not accept the token - check $TOKEN_FILE"
        else
            warn "Health check failed - service may still be starting"
        fi
    fi
else
    error "Service failed to start. Check: journalctl -u $SERVICE_NAME"
fi

echo ""
echo -e "${GREEN}Installation complete!${NC}"
echo ""
echo "The update webhook is now running on port 5050."
echo "You can now use the 'Update' button in mc-webui GUI."
echo ""
echo "Useful commands:"
echo "  systemctl status $SERVICE_NAME        # Check status"
echo "  sudo journalctl -u $SERVICE_NAME -f   # View logs"
if [ "$INSTALL_MODE" == "standalone" ]; then
    echo "  curl -fsSL $RAW_BASE/install.sh | sudo bash -s -- --uninstall"
else
    echo "  sudo $0 --uninstall                   # Uninstall"
fi
