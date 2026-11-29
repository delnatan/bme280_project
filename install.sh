#!/usr/bin/env bash
# One-time setup on the Raspberry Pi (safe to re-run): system packages, I2C,
# and the systemd service. Run it from the cloned repo as the user the
# service should run as:  ./install.sh
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"
SERVICE=bme280-web.service
PORT=8000
RUN_USER=$(id -un)
APP_DIR=$(pwd)

# Debian packages matching the pins in requirements.txt.
APT_PACKAGES=(python3-fastapi python3-uvicorn python3-smbus2 python3-bme280 i2c-tools curl)

echo "==> Installing system packages"
sudo apt-get update -qq
sudo apt-get install -y -qq "${APT_PACKAGES[@]}"

echo "==> Enabling I2C"
if command -v raspi-config >/dev/null; then
    sudo raspi-config nonint do_i2c 0
fi
sudo usermod -aG i2c "$RUN_USER"

mkdir -p data

echo "==> Installing $SERVICE (user: $RUN_USER, dir: $APP_DIR)"
sed -e "s|^User=.*|User=$RUN_USER|" \
    -e "s|^WorkingDirectory=.*|WorkingDirectory=$APP_DIR|" \
    "systemd/$SERVICE" | sudo tee "/etc/systemd/system/$SERVICE" >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --quiet "$SERVICE"
sudo systemctl restart "$SERVICE"

echo "==> Waiting for the service to report healthy"
for _ in $(seq 1 45); do
    sleep 1
    if curl -fs "http://localhost:$PORT/api/health" >/dev/null; then
        echo "OK. Dashboard: http://$(hostname).local:$PORT"
        exit 0
    fi
done
echo "Service did not become healthy within 45 s:" >&2
curl -s "http://localhost:$PORT/api/health" >&2 || true
echo >&2
sudo journalctl -u "$SERVICE" -n 20 --no-pager >&2
echo "(If I2C was just enabled, a reboot may be needed.)" >&2
exit 1
