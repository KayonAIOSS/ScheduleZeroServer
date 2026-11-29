# ScheduleZero sync protocol (v2)

Plain HTTP + JSON, so the Android app, the web app, or anything else can talk to the same server.
Clients have a main and a backup server and fall back to the backup when the main one can't be
reached. Servers sync everything with each other (see below), including accounts, passwords and
login tokens, so one sign-in works on both. For every kind of data the most recent change wins.

## Accounts

Accounts live on the server (no names in the code). Anyone can create one from the app:

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET  | `/api/users` | – | `{"users":[{"id","name","color","accent","hasPassword"}]}` |
| POST | `/api/users/create` | – | `{"name","color","accent","password"}` → `{"id","token","users"}`. `400` with a readable `error`. |
| POST | `/api/users/update` | Bearer | Your own `{"name"?, "color"?, "accent"?}` → `{"user","users"}` |

`color` is `#RRGGBB` with at least one channel at `FF` (bright colours: red, cyan, white…). `accent`
(the small inner circle) can be any colour, black included; it defaults to `color`. Names are unique
(any case), up to 24 characters. Ids look like `u3f9a01c2b4`. `hasPassword` false means the password
was reset (or its file deleted): the app asks that person to set a new one.

One person can use any number of devices. Each install generates a random device ID and sends it in
`X-Device-Id` (plus optional `X-Device-Name`, `X-Platform`: `android` / `web`).

## Day entries

Keyed by the **work day** as `YYYY-MM-DD`. Times are minutes after midnight of that work day, to the minute,
from 300 (5:00 AM) to 1560 (2:00 AM the next morning). A shift ending after
midnight still belongs to the day it started.

```json
{"type": "work", "start": 1005, "end": 1440, "updated": 1795725900000}
{"type": "off",  "updated": 1795725900000}
{"type": "none", "updated": 1795725900000}
```

`none` is a deletion marker ("not entered"). `updated` is **when the edit was made**, in Unix ms on
the server's clock: devices add the offset they learn from `serverTime` (in `/api/state` and
`/api/schedule` responses) to their own clock, and remember it for offline edits. The server keeps
whichever version of a day has the highest `updated` (the most recent edit wins). An edit made
offline uploads later but keeps its original time, so it never overwrites a later edit from
another device. Uploads with `updated` more than 2 minutes in the server's future are clamped to
the server's current time, so a phone with a wrong clock can't win forever.

Reminders and similar device settings are per-device. Account-wide preferences use `/api/prefs` (below).

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET  | `/api/ping` | – | Health check, `users`, `version`, and `backups` (other servers' own addresses, for the web app's backup). |
| GET  | `/api/auth/status?person=ID` | – | `{"person":"ID","hasPassword":true}` |
| POST | `/api/auth/setup` | – | First-time password. Body `{"person","password","deviceId","deviceName","platform"}` → `{"token"}`. `409` if a password already exists. Min length 4. |
| POST | `/api/auth/login` | – | Same body → `{"token"}`. `401` wrong password, `404` no password set (go to setup). |
| GET  | `/api/state?since=REV&wait=25` | Bearer | Long-poll. Returns immediately with the full state if the server's `rev` > `since`, otherwise waits up to `wait` seconds (max 25) and returns `{"rev":N,"unchanged":true}`. Use `since=-1&wait=0` for a one-shot fetch. |
| POST | `/api/schedule` | Bearer | Upload your own days: `{"days":{"2026-11-25":{...entry...}}}` → `{"applied":n,"rev":N}`. You can only write the person your token belongs to. |
| GET  | `/api/devices` | Bearer | Your own devices and when they were last seen. |

Auth header: `Authorization: Bearer <token>`. Tokens look like `<id>.<random>`.

Full state:

```json
{
  "rev": 42,
  "serverTime": 1795725900000,
  "you": "u3f9a01c2b4",
  "people": {
    "u3f9a01c2b4": {"2026-11-25": {"type": "work", "start": 960, "end": 1440, "updated": 1795725900000}},
    "u8c21d0e7aa": {"2026-11-25": {"type": "off", "updated": 1795725900000}}
  }
}
```

`/api/ping` also reports `version`, `web` (serves the web app) and `push` (web push available).

## Carpools and inbox

A carpool is a **request** ("can someone drive me?") or an **offer** ("I can drive you") for one day
and one direction, `to` work or `from` work. The two directions are independent. Everyone sees all
carpools in `/api/state` (`"carpools": [...]`); each device also gets its person's `"inbox"`
(newest first, up to 100 messages).

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/api/carpool` | Bearer | `{"action":"create","kind":"request"\|"offer","day","dir":"to"\|"from","to":["<id>",...],"note"}` |
| POST | `/api/carpool` | Bearer | `{"action":"respond","id","answer":"yes"\|"no"}`, only by a person it was sent to; can be changed later |
| POST | `/api/carpool` | Bearer | `{"action":"cancel","id"}`, only by the sender |
| POST | `/api/inbox/read` | Bearer | `{"ids":[...]}` or `{"all":true}` |

Each person can have at most 3 open requests/offers (not cancelled, today or later), and only one
per day and direction; a 4th or a duplicate gets `400` with a readable `error`.

## Preferences (follow the account)

`POST /api/prefs` (Bearer) with the whole object; `/api/state` returns yours as `prefs`. The most
recent `updated` wins, across devices and servers.

```json
{"updated": 1795725900000, "theme": "midnight:purple:material", "nicknames": {"<id>": "Sam"},
 "hourlyRate": 18.5, "taxRate": 15, "clockStyle": "android", "scheduleName": "K. Smith"}
```

## Schedule photo (experimental)

`POST /api/ocr` (Bearer) `{"image": base64 JPEG/PNG, "name": "name as printed", "week": "YYYY-MM-DD"}`
→ `{"days": {"YYYY-MM-DD": {"type":"work","start","end","text"} | {"type":"off"} | {"type":"unknown"}}}`
or `{"error"}`. Needs Tesseract on the server. The app shows the result for checking before saving.

Carpool: `{"id","from","kind","day","dir","to":[...],"note","created","cancelled":ms|0,"responses":{"<id>":{"answer":"yes","at":ms}}}`.
Each create, answer and cancel makes inbox messages for the other people involved:
`{"id","to","from","kind":"carpool-new|carpool-answer|carpool-cancel","carpool","title","body","created","read":ms|0}`.
Devices notify about new unread messages. Android does it on sync; the web app gets a web push from
the server with a "Mark as read" button. Confirm/deny is never on a notification, only in the app.
Servers merge carpools (answers per person, newest wins) and messages (read = latest) during peer sync.

## Owner and "reset all data"

The first account made on an empty server is its **owner** (`"owner": true` in `/api/users`; the
apps don't show it, they only enable the reset for that account). `GET /api/users` also says
`"setup": true` while there are no accounts, and the apps then show the setup screen.
`POST /api/users/create` on an empty server takes `resetPhrase` (default `IWantToDeleteAllData`):
the case-sensitive phrase that confirms a reset. It isn't a secret.

| Method | Path | Notes |
|---|---|---|
| GET | `/api/admin/reset-phrase` | Owner only: `{"phrase"}` |
| POST | `/api/admin/reset` | Owner only: `{"phrase"}`. Deletes everything (accounts, schedules, carpools, messages, debts, passwords, devices) on this server and tells `SZ_PEERS` at once. |
| POST | `/api/peer/reset` | Server-to-server (`X-Peer-Key`): `{"resetAt"}` |

Every snapshot carries `resetAt`. A server that sees a newer `resetAt` from a peer resets itself, and
anything older than `resetAt` (from a peer that missed it, or a phone's offline edits) is ignored.
Servers from before owners existed: `SZ_OWNER=<name or id>` or `--set-owner NAME`.

## Inbox dismiss and debts

`POST /api/inbox/dismiss` `{"ids": [...]}` removes messages from that person's inbox for good (the
`dismissed` time spreads to the other servers).

Debts: `state` includes `debts` the person is in. `POST /api/debts` `{"debt": {...}}` adds one (no
`id`) or changes one: `{"id", "with": account id or "", "name": someone without an account,
"dir": "owe" | "owed" (from the adder's side), "amount", "note", "paid": time or 0, "deleted": time or 0}`.
Both people see a debt; the other person may only change `paid`. The most recent change wins.

## Web address prefix

The web container runs under a path such as `https://example.com/ScheduleZero` (`SZ_BASE_PATH`). The server
accepts paths with or without that prefix, so it works whether or not the reverse proxy strips it.
API responses allow any origin (CORS), so the web app can use another server as its backup.

## Web push (web app reminders)

Android schedules its own alarms. A web page can't wake itself up, so the web app uploads the
reminders it wants and the server sends them as payload-less web pushes (VAPID, RFC 8292). The
service worker then fetches the text from the inbox. Each server has its own key pair
(`vapid.json` in the data directory) and its own subscriptions (`push.json`); none of this is synced.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET  | `/api/push/key` | – | `{"publicKey"}` for `pushManager.subscribe`. |
| POST | `/api/push/subscribe` | Bearer | `{"deviceId","subscription":{endpoint,keys}}` → `{"key"}` (inbox key for the service worker). |
| POST | `/api/push/schedule` | Bearer | `{"deviceId","items":[...]}` replaces this device's reminders. |
| POST | `/api/push/unsubscribe` | Bearer | `{"deviceId"}` |
| POST | `/api/push/test` | Bearer | `{"deviceId"}` sends a test reminder now. |
| GET  | `/api/push/inbox?device=&key=` | inbox key | Pops one message: `{"message":{id,title,body,tag,snoozable}}` or `{"message":null}`. |
| POST | `/api/push/snooze` | inbox key | `{"deviceId","key","id"}` sends that reminder again in 15 minutes. |

Item: `{"id":"shift-2026-11-27","at":ms,"until":ms,"title","body","check":{...}}`. `check` keeps
stale reminders from firing, like Android's alarm receiver: `{"type":"shift","day","start"}` only
fires if that day is still work starting at `start`; `{"type":"weekly","week":"YYYY-MM-DD"}` only fires
if that Monday–Sunday week is still empty. Reminders more than 6 h late are dropped.

## Server-to-server sync

Both endpoints need the header `X-Peer-Key: <SZ_PEER_KEY>` (identical on all servers); otherwise `403`.

| Method | Path | Purpose |
|---|---|---|
| GET  | `/api/peer/state` | Full state, same shape as `/api/state`. |
| POST | `/api/peer/merge` | `{"people":{...}}`. Merged last-write-wins per day. |

A server with `SZ_PEERS` set does GET + merge + POST every `SZ_PEER_INTERVAL` seconds. Only one side
needs to be configured. Peer state also carries `passwords` (hash, salt, `changed`, token hashes):
the most recently changed password wins; for the same password, login tokens are combined. A reset
is a record with no hash, so it spreads too (an old password can't come back from the other server).
Never delete a password file by hand: use `--reset-password NAME` or `SZ_RESET_PASSWORDS`.

## Client loop (what Android and the web app do)

1. Pick a person (no free-text usernames). `GET /api/auth/status` → show "create password" or "enter password".
2. Store the token. On any `401`: drop the token, call `/api/auth/status` again and show the right password screen.
   (Deleting `passwords/<person>.json` on the server voids every token for that person but keeps their schedule.)
3. While the app is open: keep a long-poll running (`since` = last `rev` seen). After every local edit,
   immediately `POST /api/schedule` with the changed days; if offline, keep them marked "dirty" and retry later.
4. When merging the server's copy of your own days, take a day only if its `updated` is newer than
   yours, and then also drop your unsent edit for that day (it's older, the server would reject it).
   `POST /api/schedule` returns `applied`; if it's less than the number of days sent, another device
   edited some of them later, so fetch the full state next (`since=-1`).
5. Network errors are normal (phone asleep, no signal). Back off quietly and retry; never alert the user.
