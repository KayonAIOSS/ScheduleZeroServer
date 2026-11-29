#!/bin/sh
# Installs (or updates) the ScheduleZero server as a systemd service on Debian/Ubuntu.
# Run from this folder:  sudo sh install.sh
#
# Server-specific settings live in /etc/schedulezero.env (created on first install, never
# overwritten). Optional, to set them while installing:
#   sudo SZ_SET_PEERS=https://other.example/ScheduleZero SZ_SET_PUBLIC_URL=https://this.example \
#        SZ_SET_PEER_KEY=... sh install.sh
set -e
cd "$(dirname "$0")"
command -v python3 >/dev/null || { apt-get update && apt-get install -y python3; }
# Tesseract reads photos of printed schedules (optional "scan schedule" feature).
command -v tesseract >/dev/null || apt-get install -y tesseract-ocr >/dev/null 2>&1 || echo "(tesseract not installed: photo import off)"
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
SZ_PEERS=
# This server's own address, sent to the servers above so their web apps can use it as a backup.
SZ_PUBLIC_URL=
# Must be identical on every server that syncs. Give this to whoever runs the other server.
SZ_PEER_KEY=$KEY
ENV
  echo "Created /etc/schedulezero.env (peer key inside)."
fi
set_env() {  # set_env NAME VALUE
  if grep -q "^$1=" /etc/schedulezero.env; then sed -i "s#^$1=.*#$1=$2#" /etc/schedulezero.env
  else echo "$1=$2" >> /etc/schedulezero.env; fi
  echo "$1 updated."
}
[ -n "$SZ_SET_PEERS" ] && set_env SZ_PEERS "$SZ_SET_PEERS"
[ -n "$SZ_SET_PUBLIC_URL" ] && set_env SZ_PUBLIC_URL "$SZ_SET_PUBLIC_URL"
[ -n "$SZ_SET_PEER_KEY" ] && set_env SZ_PEER_KEY "$SZ_SET_PEER_KEY"
systemctl daemon-reload
systemctl enable --now schedulezero
systemctl restart schedulezero
sleep 1
systemctl --no-pager --lines=3 status schedulezero || true
echo
echo "Check:  curl http://127.0.0.1:8787/api/ping"
echo "Reset a password:  sudo -u schedulezero python3 /opt/schedulezero/schedulezero_server.py --data /var/lib/schedulezero --reset-password NAME"
