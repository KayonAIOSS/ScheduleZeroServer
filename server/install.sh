#!/bin/sh
# Installs (or updates) the ScheduleZero server as a systemd service on Debian.
# Run from this folder:  sudo sh install.sh
set -e
cd "$(dirname "$0")"
command -v python3 >/dev/null || { apt-get update && apt-get install -y python3; }
id schedulezero >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin schedulezero
install -d -m 755 /opt/schedulezero
install -m 644 schedulezero_server.py /opt/schedulezero/schedulezero_server.py
install -d -m 750 -o schedulezero -g schedulezero /var/lib/schedulezero /var/lib/schedulezero/passwords
install -m 644 schedulezero.service /etc/systemd/system/schedulezero.service
if [ ! -f /etc/schedulezero.env ]; then
  KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")
  umask 077
  cat > /etc/schedulezero.env <<ENV
# Other ScheduleZero servers to keep in sync with (comma separated). Unreachable ones are ignored.
SZ_PEERS=https://pciememorycontroller.com/ScheduleZero
# Must be identical on every server that syncs. Give this to whoever runs the other server.
SZ_PEER_KEY=$KEY
ENV
  echo "Created /etc/schedulezero.env (peer key inside)."
fi
# The backup server moved under /ScheduleZero (2026-11): update the old default address.
sed -i 's#^SZ_PEERS=https://pciememorycontroller.com$#SZ_PEERS=https://pciememorycontroller.com/ScheduleZero#' /etc/schedulezero.env
# SZ_SET_PEER_KEY=... sh install.sh  replaces the shared key (to match the TrueNAS server).
if [ -n "$SZ_SET_PEER_KEY" ]; then
  sed -i "s#^SZ_PEER_KEY=.*#SZ_PEER_KEY=$SZ_SET_PEER_KEY#" /etc/schedulezero.env
  echo "Peer key updated."
fi
systemctl daemon-reload
systemctl enable --now schedulezero
systemctl restart schedulezero
sleep 1
systemctl --no-pager --lines=3 status schedulezero || true
echo
echo "Check:  curl http://127.0.0.1:8787/api/ping"
echo "Reset a password:  sudo rm /var/lib/schedulezero/passwords/<samuel|autism|kawaii>.json"
