#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  cat <<EOF
Usage:
  sudo ./setup.sh proxy [env-file]
  sudo ./setup.sh server [env-file]

Examples:
  sudo ./setup.sh proxy .env
  sudo ./setup.sh server .env

Run on the Raspberry Pi with 'proxy' and on the Minecraft PC with 'server'.
The script is safe to rerun to update the installation.
EOF
}

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run this script with sudo/root."
  exit 1
fi

if [[ "${1:-}" != "proxy" && "${1:-}" != "server" ]]; then
  usage
  exit 1
fi

ROLE="$1"
ENV_SOURCE="${2:-$SCRIPT_DIR/.env}"

if [[ ! -f "$ENV_SOURCE" ]]; then
  echo "ERROR: environment file not found: $ENV_SOURCE"
  echo "Copy example.env to .env and edit it first."
  exit 1
fi

# Keep configuration as data. Do not 'source' the .env file as shell code.
ENV_NAME="$(basename -- "$ENV_SOURCE")"

install_common() {
  apt-get update
  apt-get install -y python3 python3-venv python3-pip
}

copy_env() {
  local destination="$1"
  install -d -m 0750 "$destination"
  install -o root -g root -m 0600 "$ENV_SOURCE" "$destination/.env"
}

install_proxy() {
  apt-get install -y iproute2 iputils-arping
  install_common

  local dir="/opt/mc-server-proxy"
  local venv="$dir/venv"
  local unit="/etc/systemd/system/mc-server-proxy.service"

  install -d -m 0750 "$dir"
  install -o root -g root -m 0644 "$SCRIPT_DIR/server-proxy.py" "$dir/server-proxy.py"
  copy_env "$dir"

  python3 -m venv "$venv"
  "$venv/bin/python" -m pip install --upgrade pip
  "$venv/bin/pip" install --requirement "$SCRIPT_DIR/requirements.txt"

  cat >"$unit" <<EOF
[Unit]
Description=Minecraft IP-Alias Wake Gatekeeper
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$dir
EnvironmentFile=$dir/.env
ExecStart=$venv/bin/python $dir/server-proxy.py
Restart=on-failure
RestartSec=5
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
EOF

  chmod 0644 "$unit"
  systemctl daemon-reload
  systemctl enable mc-server-proxy.service
  systemctl restart mc-server-proxy.service

  echo
  echo "Pi proxy installed and started."
  echo "Check it with: sudo journalctl -u mc-server-proxy.service -f"
}

remove_old_server_cron() {
  local current filtered
  current="$(mktemp)"
  filtered="$(mktemp)"
  trap 'rm -f "$current" "$filtered"' RETURN

  crontab -l 2>/dev/null >"$current" || true
  grep -v -E 'server-regulator\.py|mc-server-regulator' "$current" >"$filtered" || true
  crontab "$filtered"
}

install_server() {
  install_common

  local dir="/opt/mc-server-regulator"
  local venv="$dir/venv"
  local unit="/etc/systemd/system/mc-server-regulator.service"
  local timer="/etc/systemd/system/mc-server-regulator.timer"

  install -d -m 0750 "$dir"
  install -o root -g root -m 0644 "$SCRIPT_DIR/server-regulator.py" "$dir/server-regulator.py"
  copy_env "$dir"

  python3 -m venv "$venv"
  "$venv/bin/python" -m pip install --upgrade pip
  "$venv/bin/pip" install --requirement "$SCRIPT_DIR/requirements.txt"

  cat >"$unit" <<EOF
[Unit]
Description=Minecraft idle shutdown check
After=docker.service

[Service]
Type=oneshot
User=root
WorkingDirectory=$dir
EnvironmentFile=$dir/.env
ExecStart=$venv/bin/python $dir/server-regulator.py
TimeoutStartSec=45
EOF

  cat >"$timer" <<EOF
[Unit]
Description=Run Minecraft idle shutdown check every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=5s
Persistent=true

[Install]
WantedBy=timers.target
EOF

  chmod 0644 "$unit" "$timer"

  # Remove the old cron implementation so it cannot fight the timer.
  remove_old_server_cron

  systemctl daemon-reload
  systemctl enable --now mc-server-regulator.timer

  echo
  echo "Server regulator installed."
  echo "Check it with: sudo systemctl status mc-server-regulator.timer"
  echo "Check runs with: sudo journalctl -u mc-server-regulator.service"
}

case "$ROLE" in
proxy) install_proxy ;;
server) install_server ;;
esac
