# ScheduleZero server

Runs on `debian-server` (Tailscale `100.93.228.123`), port `8787`. Python 3 standard library only.

## Install / update (on debian-server)

Copy this `server/` folder over, then:

```sh
sudo sh install.sh
curl http://127.0.0.1:8787/api/ping
```

That creates a `schedulezero` system user, installs to `/opt/schedulezero`, stores data in
`/var/lib/schedulezero`, and runs it as the `schedulezero` systemd service (auto-starts on boot,
restarts if it crashes). Re-run `install.sh` after copying a new `schedulezero_server.py` to update.

Try it without installing: `python3 schedulezero_server.py --port 8787 --data ./data`

## Day-to-day

| Task | Command |
|---|---|
| Status | `systemctl status schedulezero` |
| Logs (quiet by design) | `journalctl -u schedulezero -f` |
| **Reset someone's password** | `sudo -u schedulezero python3 /opt/schedulezero/schedulezero_server.py --data /var/lib/schedulezero --reset-password kawaii` (or `samuel` / `autism`). Applies to both servers. |
| See who's signed in where | `sudo cat /var/lib/schedulezero/devices.json` |
| Back up everything | `sudo tar czf sz-backup.tgz -C /var/lib schedulezero` |

Resetting a password only removes that password and signs out that person's devices. Their
schedule and device list stay. The next time their app connects, it asks them to create a new password.

The server never contacts phones. Phones connect to it, so a phone being off or out of signal never
shows up as an error. It keeps the newest copy of everyone's schedule and serves it to whoever asks.

Using `--verbose` logs every request (for debugging only).

## Backup server (friend's TrueNAS at pciememorycontroller.com)

The apps have a **main** and a **backup** server (Settings > Account & sync, with a "Swap main and
backup" button). They use the main one and fall back to the backup automatically when the main is
unreachable. The servers keep each other in sync, so it doesn't matter which one a phone talks to.

- `install.sh` creates `/etc/schedulezero.env` with `SZ_PEERS=https://pciememorycontroller.com` and a
  random `SZ_PEER_KEY`. debian-server pulls from and pushes to the NAS every 20 seconds. Until the
  NAS is set up, that fails silently.
- The NAS needs the **same** `SZ_PEER_KEY`. Read it with `sudo cat /etc/schedulezero.env` and send it privately.
- NAS setup: `truenas/docker-compose.yml` (TrueNAS SCALE > Apps > Custom App > Install via YAML),
  plus a reverse proxy giving `https://pciememorycontroller.com` an HTTPS certificate in front of port 8787.
  The server can also do HTTPS itself with `SZ_CERT` / `SZ_KEY` (PEM files).
- Passwords and logins sync between the servers: set or reset a password on either one and it
  applies to both (the most recent change wins).
  If one server's password is reset, only that server asks again.

See `PROTOCOL.md` for the API. The Android app (`app/`) and the web app (GitHub KayonAIOSS/ScheduleZeroWeb, local `ios/` folder) both follow it.

The same server file runs on the TrueNAS inside the web app's container, where it also serves the web app
(any non-/api path) and sends web-push reminders. Without a `web/` folder next to it, it stays sync-only.
