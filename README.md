# ScheduleZero Server

*Schedule zero vibe coded work application, web version.*

The ScheduleZero app for iPhones, computers and any browser: **Rust compiled to WebAssembly**, with
the same features as the Android app. It comes in one container together with the sync server, for
the TrueNAS at **https://pciememorycontroller.com**.

- **Phones:** layout tuned for iPhone, which installs it with Safari → Share → Add to Home Screen.
  It opens full screen with no App Store, no SideStore and no 7-day expiry. Android keeps its own app.
- **Desktop:** a separate layout with a sidebar, a 7-column week grid and dialogs instead of sheets.
- **Sync:** the container runs the same server as debian-server. The two servers copy everyone's
  schedules to each other every 20 seconds using the shared peer key, so the web app, the Android
  app (main or backup server) and every device agree.
- **Reminders:** shift reminders, snooze and the Sunday check-in use web push from the server. On
  iPhone they need iOS 16.4+ and the Home Screen install.

Installing: [INSTALL.md](INSTALL.md).

## Layout

| Folder | What |
|---|---|
| `server/` | The sync server (`schedulezero_server.py`, Python standard library only), its tests, `PROTOCOL.md`, and the debian install (`install.sh`, `schedulezero.service`). |
| `truenas/` | `schedulezero.yaml`: paste into TrueNAS → Apps → Install via YAML. |
| `Dockerfile` | Builds the web app from [ScheduleZeroClient](https://github.com/KayonAIOSS/ScheduleZeroClient) (checked out into `client/`) and puts it next to the server. |

The apps (Android and web) live in **ScheduleZeroClient**.

## Building

`.github/workflows/build.yml` runs the server tests and builds `ghcr.io/kayonaioss/schedulezeroweb`
on every push, on demand, and every 30 minutes, but only rebuilds when the server or client code changed.

## Keeping Android and web in step

Both apps follow `server/PROTOCOL.md`. When one app gets a feature or fix, it should be applied to
the other where it makes sense. Platform-only differences:

- The web app talks only to the server that served it (browsers block an https page from calling the
  plain-http Tailscale server). Server-to-server sync covers the rest, so it has no server fields in Settings.
- Reminders are server-sent web pushes instead of local alarms, and iPhone has no Snooze button.
  Android and desktop Chrome do.
- No "network access is off" or "exact alarms" rows; the web has no such switches.
