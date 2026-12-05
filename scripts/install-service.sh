#!/usr/bin/env bash
# Installs ATVBridge as a system service that starts on boot (ports 53/80/443).
# Run from the repo root:  ./scripts/install-service.sh
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# The invoking user, even after this script re-execs itself through sudo
# (plain `id -un` would return root on the second pass and the service would
# run as root with its data under /root).
USER_NAME="${SUDO_USER:-$(id -un)}"
UNIT="/etc/systemd/system/atvbridge.service"

if [[ $EUID -ne 0 ]]; then
    echo "This script needs sudo (it installs a systemd service)."
    exec sudo "$0"
fi

echo "Installing ATVBridge service"
echo "  repo:   $DIR"
echo "  user:   $USER_NAME"
echo "  unit:   $UNIT"

sed -e "s|__DIR__|$DIR|g" -e "s|__USER__|$USER_NAME|g" "$DIR/atvbridge.service" > "$UNIT"

systemctl daemon-reload
systemctl enable --now atvbridge.service
sleep 2
systemctl --no-pager -l status atvbridge.service | head -12 || true

echo
echo "Done. Recent logs: journalctl -u atvbridge -f"
echo "Next: set the Apple TV's DNS to this PC's IP - see docs/SETUP.md"
