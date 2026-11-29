# ScheduleZero server

Runs as a systemd service on Debian/Ubuntu, port `8787` (Python 3 standard library only), or in
Docker (see the repo's `Dockerfile` / `truenas/`).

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
| **Reset someone's password** | `sudo -u schedulezero python3 /opt/schedulezero/schedulezero_server.py --data /var/lib/schedulezero --reset-password NAME`. Applies to both servers. |
| See who's signed in where | `sudo cat /var/lib/schedulezero/devices.json` |
| Back up everything | `sudo tar czf sz-backup.tgz -C /var/lib schedulezero` |

Resetting a password only removes that password and signs out that person's devices. Their
schedule and device list stay. The next time their app connects, it asks them to create a new password.

The server never contacts phones. Phones connect to it, so a phone being off or out of signal never
shows up as an error. It keeps the newest copy of everyone's schedule and serves it to whoever asks.

Using `--verbose` logs every request (for debugging only).

## Two servers

Run two servers (for example one at home and one in Docker on a NAS) and they keep each other in
sync: accounts, passwords, schedules, carpools, inbox and preferences, newest change wins.

- In `/etc/schedulezero.env` on one of them set `SZ_PEERS` to the other's address, and `SZ_PEER_KEY`
  to the same secret on both. Only one side needs `SZ_PEERS`.
- `SZ_PUBLIC_URL`: this server's own address. It is sent to the other server, which offers it to its
  web app as the backup server.
- Deleting a password file by hand counts as a reset and spreads to the other server.
