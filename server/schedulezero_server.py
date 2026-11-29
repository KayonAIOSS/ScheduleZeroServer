#!/usr/bin/env python3
"""
ScheduleZero sync server.

* Python 3.8+ standard library only. No pip installs.
* Devices always connect TO the server; the server never contacts devices, so a phone being
  offline or unreachable is completely normal and is never logged as an error.
* The server keeps the newest version of every person's schedule (last-write-wins per day)
  and hands it to every device that asks.
* Live updates use HTTP long-polling (GET /api/state?since=REV&wait=25), which any client
  (Android, iOS) can implement with a plain HTTP library. See PROTOCOL.md.

Server-to-server sync (optional): set SZ_PEERS to one or more other ScheduleZero servers
(comma separated) and SZ_PEER_KEY to the same secret on every server. Every SZ_PEER_INTERVAL
seconds (default 20) this server pulls each peer's schedules and pushes its own, so all servers
converge on the newest copy of every day. Only ONE side needs SZ_PEERS (e.g. the server that can
reach the other one). Passwords are never shared between servers. Unreachable peers are silent.

Web app (optional): if a `web/` folder sits next to this file (or SZ_WEB points at one), every
non-/api path serves the ScheduleZero web app from it. Without that folder the server is sync-only.

Web push (for the web app's reminders): the browser registers a push subscription and uploads
the reminders it wants; this server sends them at the right time with VAPID (RFC 8292). Pushes
carry no payload: the service worker fetches the text from /api/push/inbox. Keys are made on
first start and stored in the data directory.

Data directory layout (default: ./data, override with --data or SZ_DATA):
    schedules.json          every person's days + a global revision counter
    devices.json            devices that have signed in (informational only)
    push.json               web-push subscriptions and their queued reminders
    vapid.json              this server's web-push key pair
    passwords/<person>.json password hash + login tokens for that person.
                            Deleting this file ONLY resets that person's password: their
                            schedule and device list are untouched, and their devices will be
                            asked to create a new password the next time they connect.
"""

import argparse
import base64
import gzip
import hashlib
import hmac
import json
import os
import secrets
import ssl
import sys
import tempfile
import threading
import time
from datetime import date, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen

VERSION = "3.2.0"

def pid(person) -> str:
    """A user id from a request."""
    return str(person or "").strip().lower()[:40]


HEX = "0123456789abcdef"


def parse_color(c, main: bool = False):
    """"#RRGGBB" (any case) -> "#RRGGBB", or None. A main colour needs at least one channel at
    255 (bright colours: red, cyan, white... but not black or dark ones). Accents can be anything."""
    c = str(c or "").strip().lower()
    if len(c) != 7 or c[0] != "#" or any(ch not in HEX for ch in c[1:]):
        return None
    rgb = [int(c[i:i + 2], 16) for i in (1, 3, 5)]
    if main and max(rgb) != 255:
        return None
    return c.upper()


def clean_name(n) -> str:
    return " ".join(str(n or "").split())[:24]


# Colours for accounts made from data saved before accounts lived on the server.
LEGACY_COLORS = ["#FF3D3D", "#3D8BFF", "#9C4DFF", "#3DFF8B", "#FFB33D", "#3DF2FF"]

PROTOCOL_VERSION = 2
MAX_WAIT_SECONDS = 25
KEEP_DAYS = 16 * 7          # history kept on the server
MAX_FUTURE_DAYS = 400       # ignore absurd dates
PBKDF2_ITERATIONS = 200_000
MIN_PASSWORD_LEN = 4
MAX_BODY = 256 * 1024
MAX_OCR_BODY = 12 * 1024 * 1024   # a phone photo of a printed schedule, base64
MAX_CARPOOLS = 3                  # open requests + offers per person
FUTURE_SLACK_MS = 2 * 60 * 1000  # device edit times further ahead than this are clamped to now
MESSAGE_KEEP_DAYS = 60
INBOX_LIMIT = 100
DIR_WORDS = {"to": "to work", "from": "home from work"}
BASE_PATH = ""  # e.g. "/ScheduleZero"; set from SZ_BASE_PATH in main()
WORK_MIN, WORK_MAX = 5 * 60, 26 * 60   # 5 AM .. 2 AM next day, in work-day minutes
# The phrase that confirms "reset all data" unless the owner picks another one at setup. It isn't a
# secret: the owner's app shows it, and typing it is the "are you sure?".
DEFAULT_RESET_PHRASE = "IWantToDeleteAllData"
DEBT_KEEP_DAYS = 400


def now_ms() -> int:
    return int(time.time() * 1000)


def atomic_write_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


class Store:
    """All state lives here. One lock; the data set is tiny (3 people x a few months)."""

    def __init__(self, data_dir: str):
        self.dir = os.path.abspath(data_dir)
        self.pw_dir = os.path.join(self.dir, "passwords")
        os.makedirs(self.pw_dir, exist_ok=True)
        self.sched_path = os.path.join(self.dir, "schedules.json")
        self.dev_path = os.path.join(self.dir, "devices.json")
        self.cond = threading.Condition()
        raw = read_json(self.sched_path, {})
        self.rev = int(raw.get("rev", 0))
        # Accounts: {id: {"name", "color", "accent", "created", "updated"}}.
        self.users = {}
        for uid, u in dict(raw.get("users", {})).items():
            clean = clean_user(u)
            if clean:
                self.users[pid(uid)] = clean
        # Data saved before accounts lived on the server: an account for each schedule owner and
        # each password file, so nobody loses their schedule or login.
        legacy = [w for w in (raw.get("people") or {}) if pid(w) not in self.users]
        legacy += [f[:-5] for f in sorted(os.listdir(self.pw_dir))
                   if f.endswith(".json") and not f.startswith(".") and f[:-5] not in self.users and f[:-5] not in legacy]
        for i, who in enumerate(legacy):
            col = LEGACY_COLORS[i % len(LEGACY_COLORS)]
            self.users[pid(who)] = {"name": clean_name(who.capitalize()) or "User", "color": col, "accent": col,
                                    "created": 0, "updated": 1}
        self.people = {u: dict((raw.get("people") or {}).get(u, {})) for u in self.users}
        self.carpools = {}
        for cid, rec in dict(raw.get("carpools", {})).items():
            clean = clean_carpool(rec, self.users)
            if clean:
                self.carpools[cid] = clean
        self.messages = {m: msg for m, msg in dict(raw.get("messages", {})).items()
                         if isinstance(msg, dict) and msg.get("to") in self.users}
        # Per-account preferences that follow the person to every device.
        self.prefs = {u: rec for u, rec in dict(raw.get("prefs", {})).items() if u in self.users and isinstance(rec, dict)}
        # Addresses other servers announced for themselves (offered to web apps as a backup).
        self.peer_urls = dict(raw.get("peerUrls", {}))
        # Server-wide settings: {"owner": account id, "resetPhrase": ..., "updated": ms}. The owner
        # is the first account made on the server; only they can reset all data.
        self.server = dict(raw.get("server") or {})
        # When all data was last reset (ms). Anything older from a peer or a device is ignored.
        self.reset_at = int(raw.get("resetAt", 0) or 0)
        # Money owed between people: {id: record}, see clean_debt.
        self.debts = {d: rec for d, rec in dict(raw.get("debts", {})).items() if clean_debt(rec)}
        # Other servers (from SZ_PEERS) and the shared key, set by main(); used to pass on a reset.
        self.peers, self.peer_key = [], ""
        self.devices = read_json(self.dev_path, {})
        # Password files this server has seen, so deleting one by hand counts as a reset.
        self.known_pw = read_json(os.path.join(self.pw_dir, ".known.json"), {})
        # Called with each new inbox message (from this server or a peer), outside the lock.
        self.on_new_message = None
        self._prune()
        if legacy or (raw and "users" not in raw):
            self._save_schedules()  # finish turning old data into accounts

    # ---------- schedules ----------

    def _prune(self) -> None:
        cutoff = (date.today() - timedelta(days=KEEP_DAYS)).isoformat()
        for days in self.people.values():
            for d in [d for d in days if d < cutoff]:
                del days[d]
        for cid in [c for c, rec in self.carpools.items() if str(rec.get("day", "")) < cutoff]:
            del self.carpools[cid]
        old = now_ms() - MESSAGE_KEEP_DAYS * 86_400_000
        for mid in [m for m, msg in self.messages.items() if int(msg.get("created", 0)) < old]:
            del self.messages[mid]
        gone = now_ms() - DEBT_KEEP_DAYS * 86_400_000
        for did in [d for d, rec in self.debts.items() if rec.get("deleted") and int(rec["deleted"]) < gone]:
            del self.debts[did]

    def _save_schedules(self) -> None:
        atomic_write_json(self.sched_path, {"rev": self.rev, "users": self.users, "people": self.people,
                                            "carpools": self.carpools, "messages": self.messages,
                                            "prefs": self.prefs, "peerUrls": self.peer_urls,
                                            "server": self.server, "resetAt": self.reset_at, "debts": self.debts})

    def _changed(self) -> None:
        """Call with the lock held after any change: new revision, save, wake long-polls."""
        self.rev += 1
        self._prune()
        self._save_schedules()
        self.cond.notify_all()

    def snapshot(self, person: str = None) -> dict:
        """Full state. For a device (`person` set): its own inbox. For a peer server: everything."""
        out = {
            "rev": self.rev,
            "serverTime": now_ms(),
            "users": self.users_public(),
            "people": {p: dict(days) for p, days in self.people.items()},
            "carpools": sorted(self.carpools.values(), key=lambda c: (c.get("day", ""), c.get("created", 0))),
        }
        out["resetAt"] = self.reset_at
        if person is None:
            out["users"] = dict(self.users)
            out["prefs"] = dict(self.prefs)
            out["messages"] = list(self.messages.values())
            out["passwords"] = self.password_records()
            out["server"] = dict(self.server)
            out["debts"] = list(self.debts.values())
        else:
            mine = [m for m in self.messages.values() if m.get("to") == person and not m.get("dismissed")]
            out["inbox"] = sorted(mine, key=lambda m: -int(m.get("created", 0)))[:INBOX_LIMIT]
            out["prefs"] = self.prefs.get(person, {})
            out["debts"] = self.debts_for(person)
        return out

    def wait_for_change(self, since: int, wait: float, person: str = None) -> dict:
        deadline = time.monotonic() + wait
        with self.cond:
            while self.rev <= since:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"rev": self.rev, "serverTime": now_ms(), "unchanged": True}
                self.cond.wait(remaining)
            return self.snapshot(person)

    def merge_days(self, person: str, incoming: dict, from_device: bool = False) -> int:
        """Last-write-wins per day, using each entry's `updated` timestamp (when the edit was made).

        An edit made offline uploads later but keeps its original time, so it never overwrites a
        newer edit from another device. Edits from devices can't claim a time in the future: a phone
        with a clock set ahead would otherwise beat every later edit.
        """
        applied = 0
        with self.cond:
            days = self.people[person]
            limit = now_ms() + FUTURE_SLACK_MS
            for day, entry in incoming.items():
                clean = validate_entry(day, entry)
                if clean is None:
                    continue
                if from_device and clean["updated"] > limit:
                    clean["updated"] = now_ms()
                if clean["updated"] <= self.reset_at:
                    continue  # made before all data was reset
                current = days.get(day)
                if current is None or clean["updated"] > int(current.get("updated", 0)):
                    days[day] = clean
                    applied += 1
            if applied:
                self._changed()
        return applied

    def merge_all(self, people: dict, carpools=None, messages=None, prefs=None, users=None,
                  server=None, debts=None, reset_at=None) -> int:
        """Peer sync: accounts, schedules, carpools, preferences and inbox messages from another server.
        For each item the most recent change wins. A newer "reset all data" on the other server
        resets this one too."""
        total = 0
        try:
            reset_at = int(reset_at or 0)
        except (TypeError, ValueError):
            reset_at = 0
        if reset_at > self.reset_at:
            self.wipe(reset_at)
            total += 1
        with self.cond:
            n = self._merge_server(server)
            for rec in debts if isinstance(debts, list) else []:
                n += self._merge_debt(rec)
            if n:
                self._changed()
            total += n
        if isinstance(users, dict):
            with self.cond:
                n = sum(self._merge_user(pid(uid), u) for uid, u in users.items())
                if n:
                    self._changed()
                total += n
        if isinstance(people, dict):
            for person, days in people.items():
                person = pid(person)
                if person in self.users and isinstance(days, dict):
                    total += self.merge_days(person, days)
        new_msgs = []
        with self.cond:
            changed = 0
            for rec in carpools if isinstance(carpools, list) else []:
                changed += self._merge_carpool(rec)
            for who, rec in (prefs.items() if isinstance(prefs, dict) else []):
                changed += self._merge_prefs(pid(who), rec)
            for msg in messages if isinstance(messages, list) else []:
                n, is_new = self._merge_message(msg)
                changed += n
                if is_new:
                    new_msgs.append(msg)
            if changed:
                self._changed()
        self._announce(new_msgs)
        return total + changed

    # ---------- preferences ----------

    def _merge_prefs(self, person: str, rec) -> int:
        """The most recently changed preferences win, as a whole (call with the lock held)."""
        if person not in self.users:
            return 0
        clean = clean_prefs(rec)
        if clean is None or clean["updated"] <= max(self.reset_at, int(self.prefs.get(person, {}).get("updated", 0))):
            return 0
        self.prefs[person] = clean
        return 1

    # ---------- accounts ----------

    def users_public(self) -> list:
        """Everyone's name, colours and whether they have a password (for pickers and dots)."""
        owner = self.server.get("owner")
        out = []
        for u, rec in sorted(self.users.items(), key=lambda x: (x[1].get("created", 0), x[0])):
            item = {"id": u, **{k: rec[k] for k in ("name", "color", "accent")}, "hasPassword": self.has_password(u)}
            if u == owner:
                item["owner"] = True  # may reset all data (the apps don't show it, they just allow it)
            out.append(item)
        return out

    def note_peer_url(self, url: str) -> None:
        """Another server told us its own address: offer it to web apps as their backup."""
        with self.cond:
            if url not in self.peer_urls:
                self.peer_urls[url] = now_ms()
                self._save_schedules()

    def user_name(self, person: str) -> str:
        return self.users.get(person, {}).get("name", "Someone")

    def _merge_user(self, uid: str, rec) -> int:
        clean = clean_user(rec)
        if not uid or clean is None or clean["updated"] <= int(self.users.get(uid, {}).get("updated", 0)):
            return 0
        if clean["updated"] <= self.reset_at:
            return 0
        self.users[uid] = clean
        self.people.setdefault(uid, {})
        return 1

    def _name_taken(self, name: str, except_id: str = None) -> bool:
        return any(u != except_id and r["name"].lower() == name.lower() for u, r in self.users.items())

    def create_user(self, name, color, accent, password: str, reset_phrase=None):
        """A new account with its password. Returns (id, token). The first account on an empty
        server is its owner, and sets the phrase that confirms "reset all data"."""
        name, color = clean_name(name), parse_color(color, main=True)
        accent = parse_color(accent) or color
        phrase = str(reset_phrase or "").strip() or DEFAULT_RESET_PHRASE
        if len(phrase) > 80:
            raise ValueError("Keep the reset password under 80 characters.")
        if not name:
            raise ValueError("Pick a name.")
        if not color:
            raise ValueError("Pick a bright colour (at least one of red, green or blue at full).")
        if len(password) < MIN_PASSWORD_LEN:
            raise ValueError(f"Use at least {MIN_PASSWORD_LEN} characters for the password.")
        with self.cond:
            if self._name_taken(name):
                raise ValueError("Someone already has that name.")
            uid = "u" + secrets.token_hex(5)
            first = not self.users
            self.users[uid] = {"name": name, "color": color, "accent": accent, "created": now_ms(), "updated": now_ms()}
            self.people[uid] = {}
            if first:
                self.server = {"owner": uid, "resetPhrase": phrase, "updated": now_ms()}
            self._changed()
        return uid, self.set_password(uid, password)

    def update_user(self, uid: str, fields: dict) -> dict:
        with self.cond:
            cur = dict(self.users[uid])
            if "name" in fields:
                name = clean_name(fields.get("name"))
                if not name:
                    raise ValueError("Pick a name.")
                if self._name_taken(name, uid):
                    raise ValueError("Someone already has that name.")
                cur["name"] = name
            if "color" in fields:
                c = parse_color(fields.get("color"), main=True)
                if not c:
                    raise ValueError("Pick a bright colour (at least one of red, green or blue at full).")
                cur["color"] = c
            if "accent" in fields:
                a = parse_color(fields.get("accent"))
                if not a:
                    raise ValueError("That accent isn't a colour.")
                cur["accent"] = a
            cur["updated"] = max(now_ms(), int(cur.get("updated", 0)) + 1)
            self.users[uid] = cur
            self._changed()
            return cur

    # ---------- owner and "reset all data" ----------

    def is_owner(self, person: str) -> bool:
        return bool(person) and self.server.get("owner") == person

    def reset_phrase(self) -> str:
        return str(self.server.get("resetPhrase") or DEFAULT_RESET_PHRASE)

    def set_owner(self, who: str) -> str:
        """Makes an existing account the owner (setup on servers from before owners existed)."""
        with self.cond:
            uid = pid(who)
            if uid not in self.users:
                match = [u for u, r in self.users.items() if r["name"].lower() == str(who).strip().lower()]
                if not match:
                    raise ValueError("unknown person: " + str(who))
                uid = match[0]
            if self.server.get("owner") != uid:
                self.server = {"owner": uid, "resetPhrase": self.reset_phrase(), "updated": now_ms()}
                self._changed()
            return uid

    def _merge_server(self, rec) -> int:
        if not isinstance(rec, dict):
            return 0
        try:
            updated = int(rec.get("updated", 0))
        except (TypeError, ValueError):
            return 0
        if updated <= max(self.reset_at, int(self.server.get("updated", 0) or 0)):
            return 0
        self.server = {"owner": pid(rec.get("owner") or ""), "resetPhrase": str(rec.get("resetPhrase") or "")[:80],
                       "updated": updated}
        return 1

    def wipe(self, at: int = None) -> None:
        """Deletes everything: accounts, schedules, carpools, messages, debts, passwords and devices.
        Data from before `at` that a peer or a device sends later is ignored."""
        with self.cond:
            self.reset_at = max(int(at or now_ms()), self.reset_at)
            self.users, self.people, self.carpools, self.messages = {}, {}, {}, {}
            self.prefs, self.debts, self.server = {}, {}, {}
            for f in os.listdir(self.pw_dir):
                if f.endswith(".json"):
                    try:
                        os.remove(os.path.join(self.pw_dir, f))
                    except OSError:
                        pass
            self.known_pw = {}
            self.devices = {}
            atomic_write_json(self.dev_path, self.devices)
            self._changed()

    def reset_all(self, person: str, phrase: str) -> int:
        """The owner resets every server. Returns the reset time (passed on to the peers)."""
        if not self.is_owner(person):
            raise PermissionError("Only the server's main account can reset all data.")
        if phrase != self.reset_phrase():
            raise ValueError("That isn't the reset password. It's case-sensitive.")
        at = now_ms()
        self.wipe(at)
        return at

    # ---------- debts ----------
    #
    # Money owed between people. Whoever adds it ("by") and the other person ("with", if they have
    # an account) both see it and either can mark it paid. `dir` is from the adder's side: "owe" =
    # the adder owes, "owed" = the adder is owed. Someone without an account goes in `name` and only
    # the adder sees it. The most recent change to a debt wins.

    def debts_for(self, person: str) -> list:
        mine = [d for d in self.debts.values()
                if not d.get("deleted") and (d.get("by") == person or d.get("with") == person)]
        return sorted(mine, key=lambda d: -int(d.get("created", 0)))

    def _merge_debt(self, rec) -> int:
        clean = clean_debt(rec)
        if clean is None or clean["updated"] <= self.reset_at:
            return 0
        cur = self.debts.get(clean["id"])
        if cur is not None and clean["updated"] <= int(cur.get("updated", 0)):
            return 0
        self.debts[clean["id"]] = clean
        return 1

    def debt_save(self, person: str, rec: dict) -> dict:
        """Adds or changes a debt from a device. Only the two people in it may change it."""
        with self.cond:
            rec = dict(rec or {})
            cur = self.debts.get(str(rec.get("id") or ""))
            if cur is None:
                rec["id"] = "d" + secrets.token_hex(8)
                rec["by"] = person
                rec["created"] = now_ms()
            else:
                if person not in (cur.get("by"), cur.get("with")):
                    raise PermissionError("That isn't your debt.")
                rec = {**cur, **{k: rec[k] for k in ("amount", "note", "paid", "deleted", "dir", "name") if k in rec}}
                if person != cur.get("by"):
                    # The other person may only mark it paid / unpaid.
                    rec = {**cur, "paid": rec.get("paid", cur.get("paid", 0))}
            w = pid(rec.get("with") or "")
            if w and (w not in self.users or w == rec["by"]):
                raise ValueError("Pick someone else.")
            rec["with"] = w
            rec["updated"] = max(now_ms(), int((cur or {}).get("updated", 0)) + 1)
            clean = clean_debt(rec)
            if clean is None:
                raise ValueError("Enter an amount between $0.01 and $99,999.")
            self.debts[clean["id"]] = clean
            self._changed()
            return clean

    def dismiss_messages(self, person: str, ids) -> int:
        """Removes read messages from this person's inbox for good (on every server)."""
        n = 0
        with self.cond:
            for m in self.messages.values():
                if m.get("to") == person and m["id"] in ids and not m.get("dismissed"):
                    m["dismissed"] = now_ms()
                    if not m.get("read"):
                        m["read"] = m["dismissed"]
                    n += 1
            if n:
                self._changed()
        return n

    def set_prefs(self, person: str, rec: dict) -> dict:
        """From a device. Its time can't be in the future (same rule as schedule edits)."""
        with self.cond:
            rec = dict(rec or {})
            try:
                if int(rec.get("updated", 0)) > now_ms() + FUTURE_SLACK_MS:
                    rec["updated"] = now_ms()
            except (TypeError, ValueError):
                rec["updated"] = now_ms()
            if self._merge_prefs(person, rec):
                self._changed()
            return self.prefs.get(person, {})

    # ---------- carpools & inbox ----------
    #
    # A carpool is a request ("can someone drive me?") or an offer ("I can drive you") for one day
    # and one direction: "to" work or "from" work. The two directions are independent. Each person
    # it was sent to answers yes/no in the app; every new carpool, answer and cancellation becomes
    # an inbox message for the people involved (and a notification on their devices).
    # Merging (between servers) is per field, newest wins, so nothing is lost if two servers saw
    # different answers.

    def _merge_carpool(self, rec) -> int:
        if not isinstance(rec, dict) or not isinstance(rec.get("id"), str):
            return 0
        cur = self.carpools.get(rec["id"])
        if cur is None:
            clean = clean_carpool(rec, self.users)
            if clean is None or int(clean.get("created", 0) or 0) <= self.reset_at:
                return 0
            self.carpools[clean["id"]] = clean
            return 1
        changed = 0
        if int(rec.get("cancelled", 0) or 0) > int(cur.get("cancelled", 0) or 0):
            cur["cancelled"] = int(rec["cancelled"])
            changed = 1
        for who, ans in (rec.get("responses") or {}).items():
            who = pid(who)
            if who in self.users and isinstance(ans, dict) and ans.get("answer") in ("yes", "no"):
                old = cur.setdefault("responses", {}).get(who)
                if old is None or int(ans.get("at", 0)) > int(old.get("at", 0)):
                    cur["responses"][who] = {"answer": ans["answer"], "at": int(ans.get("at", 0))}
                    changed = 1
        if changed:
            cur["updated"] = max(int(cur.get("updated", 0)), int(rec.get("updated", 0)))
        return changed

    def _merge_message(self, msg):
        """Returns (changed, is_new)."""
        if not isinstance(msg, dict) or not isinstance(msg.get("id"), str):
            return 0, False
        msg = {**msg, "to": pid(msg.get("to")), "from": pid(msg.get("from"))}
        if msg["to"] not in self.users:
            return 0, False
        cur = self.messages.get(msg["id"])
        if cur is None:
            if int(msg.get("created") or 0) <= self.reset_at:
                return 0, False
            keep = {k: msg.get(k) for k in ("id", "to", "from", "kind", "carpool", "title", "body", "created", "read", "dismissed")}
            keep["read"] = int(keep.get("read") or 0)
            keep["dismissed"] = int(keep.get("dismissed") or 0)
            self.messages[msg["id"]] = keep
            return 1, not keep["dismissed"]
        changed = 0
        for k in ("read", "dismissed"):
            if int(msg.get(k) or 0) > int(cur.get(k) or 0):
                cur[k] = int(msg[k])
                changed = 1
        return changed, False

    def _announce(self, msgs) -> None:
        """Hands fresh, unread messages to the notifier (web push). Old history from a first peer
        sync is not announced."""
        if not self.on_new_message:
            return
        recent = now_ms() - 15 * 60 * 1000
        for m in msgs:
            if not m.get("read") and int(m.get("created", 0)) > recent:
                try:
                    self.on_new_message(m)
                except Exception:
                    pass

    def _message(self, to: str, sender: str, kind: str, carpool: dict, title: str, body: str) -> dict:
        msg = {"id": "m" + secrets.token_hex(8), "to": to, "from": sender, "kind": kind,
               "carpool": carpool["id"], "title": title, "body": body, "created": now_ms(), "read": 0}
        self.messages[msg["id"]] = msg
        return msg

    def _times(self, person: str, day: str, direction: str) -> str:
        e = self.people.get(person, {}).get(day)
        if not e or e.get("type") != "work":
            return ""
        return (" · starts " + clock12(e["start"])) if direction == "to" else (" · ends " + clock12(e["end"]))

    def carpool_create(self, person: str, kind: str, day: str, direction: str, to, note: str = "") -> dict:
        rec = clean_carpool({"id": "c" + secrets.token_hex(8), "from": person, "kind": kind, "day": day,
                             "dir": direction, "to": to, "note": note, "created": now_ms()}, self.users)
        if rec is None or person in rec["to"] or not rec["to"]:
            raise ValueError("bad carpool")
        msgs = []
        with self.cond:
            today = date.today().isoformat()
            mine = [c for c in self.carpools.values()
                    if c["from"] == person and not c.get("cancelled") and c["day"] >= today]
            if any(c["day"] == rec["day"] and c["dir"] == rec["dir"] for c in mine):
                raise ValueError("You already asked or offered for that day and direction. Cancel it first to change it.")
            if len(mine) >= MAX_CARPOOLS:
                raise ValueError(f"You can have up to {MAX_CARPOOLS} open ride requests and offers. Cancel one first.")
            self.carpools[rec["id"]] = rec
            where = DIR_WORDS[direction]
            title = (f"{self.user_name(person)} asks for a ride {where}" if kind == "request"
                     else f"{self.user_name(person)} can drive you {where}")
            body = nice_day(day) + self._times(person, day, direction)
            if rec["note"]:
                body += f" · “{rec['note']}”"
            body += ". Open ScheduleZero to answer."
            for p in rec["to"]:
                msgs.append(self._message(p, person, "carpool-new", rec, title, body))
            self._changed()
        self._announce(msgs)
        return rec

    def carpool_respond(self, person: str, cid: str, answer: str) -> dict:
        msgs = []
        with self.cond:
            rec = self.carpools.get(cid)
            if rec is None or person not in rec.get("to", []) or rec.get("cancelled") or answer not in ("yes", "no"):
                raise ValueError("can't answer this carpool")
            rec.setdefault("responses", {})[person] = {"answer": answer, "at": now_ms()}
            rec["updated"] = now_ms()
            where = DIR_WORDS[rec["dir"]]
            if rec["kind"] == "request":
                title = (f"{self.user_name(person)} will drive you {where}" if answer == "yes"
                         else f"{self.user_name(person)} can't drive you {where}")
            else:
                title = (f"{self.user_name(person)} is riding with you {where}" if answer == "yes"
                         else f"{self.user_name(person)} doesn't need your ride {where}")
            msgs.append(self._message(rec["from"], person, "carpool-answer", rec, title, nice_day(rec["day"]) + "."))
            self._changed()
        self._announce(msgs)
        return rec

    def carpool_cancel(self, person: str, cid: str) -> dict:
        msgs = []
        with self.cond:
            rec = self.carpools.get(cid)
            if rec is None or rec.get("from") != person:
                raise ValueError("only the sender can cancel")
            if not rec.get("cancelled"):
                rec["cancelled"] = rec["updated"] = now_ms()
                title = f"{self.user_name(person)} cancelled the carpool {DIR_WORDS[rec['dir']]}"
                for p in rec["to"]:
                    msgs.append(self._message(p, person, "carpool-cancel", rec, title, nice_day(rec["day"]) + "."))
                self._changed()
        self._announce(msgs)
        return rec

    def mark_read(self, person: str, ids=None) -> int:
        """Marks this person's messages read (all of them when `ids` is None)."""
        n = 0
        with self.cond:
            for m in self.messages.values():
                if m.get("to") == person and not m.get("read") and (ids is None or m["id"] in ids):
                    m["read"] = now_ms()
                    n += 1
            if n:
                self._changed()
        return n

    # ---------- devices ----------

    def touch_device(self, device_id: str, person: str, name: str = None, platform: str = None) -> None:
        if not device_id:
            return
        device_id = str(device_id)[:64]
        with self.cond:
            d = self.devices.get(device_id, {})
            changed = d.get("person") != person or (name and d.get("name") != name)
            d["person"] = person
            if name:
                d["name"] = str(name)[:80]
            if platform:
                d["platform"] = str(platform)[:20]
            last = d.get("lastSeen", 0)
            d["lastSeen"] = now_ms()
            self.devices[device_id] = d
            # Avoid rewriting the file on every poll: only on changes or every 10 minutes.
            if changed or d["lastSeen"] - last > 10 * 60 * 1000:
                atomic_write_json(self.dev_path, self.devices)

    # ---------- passwords / tokens ----------

    #
    # Passwords sync between servers like everything else: each record carries `changed` (when
    # the password was set or reset) and the most recent one wins. Login tokens are shared too, so
    # signing in on one server signs you in on both. A reset is a record with no hash (not a
    # deleted file), so the other server can't bring the old password back.

    def _pw_path(self, person: str) -> str:
        return os.path.join(self.pw_dir, person + ".json")

    def _write_pw(self, person: str, rec: dict) -> None:
        atomic_write_json(self._pw_path(person), rec)
        if self.known_pw.get(person) != rec.get("changed"):
            self.known_pw[person] = rec.get("changed")
            atomic_write_json(os.path.join(self.pw_dir, ".known.json"), self.known_pw)

    def _pw(self, person: str):
        path = self._pw_path(person)
        if not os.path.isfile(path) and self.known_pw.get(person) is not None and person in self.users:
            # The file was deleted by hand: treat it as a reset so the other server follows
            # instead of handing the old password back.
            # Always newer than the deleted password, even within the same millisecond.
            self._write_pw(person, {"hash": None, "changed": max(now_ms(), int(self.known_pw[person] or 0) + 1), "tokens": []})
        rec = read_json(path, None)
        if isinstance(rec, dict) and "changed" not in rec:
            rec["changed"] = int(rec.get("created", 0) or 0)
        return rec

    def has_password(self, person: str) -> bool:
        rec = self._pw(person)
        return bool(rec and rec.get("hash"))

    def set_password(self, person: str, password: str) -> str:
        with self.cond:
            if self.has_password(person):
                raise PermissionError("exists")
            salt = secrets.token_hex(16)
            rec = {
                "salt": salt,
                "iterations": PBKDF2_ITERATIONS,
                "hash": _hash_pw(password, salt, PBKDF2_ITERATIONS),
                "created": now_ms(),
                "changed": now_ms(),
                "tokens": [],
            }
            token = self._new_token(person, rec)
            self._write_pw(person, rec)
            return token

    def reset_password(self, person: str) -> None:
        """Forgets the password (and signs out every device); the person creates a new one."""
        with self.cond:
            cur = self._pw(person) or {}
            self._write_pw(person, {"hash": None, "changed": max(now_ms(), int(cur.get("changed", 0) or 0) + 1), "tokens": []})

    def login(self, person: str, password: str):
        with self.cond:
            rec = self._pw(person)
            if not rec or not rec.get("hash"):
                return None
            expected = _hash_pw(password, rec["salt"], int(rec.get("iterations", PBKDF2_ITERATIONS)))
            if not hmac.compare_digest(expected, rec["hash"]):
                return None
            token = self._new_token(person, rec)
            self._write_pw(person, rec)
            return token

    def _new_token(self, person: str, rec: dict) -> str:
        token = person + "." + secrets.token_urlsafe(32)
        rec.setdefault("tokens", []).append(hashlib.sha256(token.encode()).hexdigest())
        rec["tokens"] = rec["tokens"][-50:]  # plenty for a handful of devices
        return token

    def password_records(self) -> dict:
        out = {}
        for p in self.users:
            rec = self._pw(p)
            if rec:
                out[p] = {k: rec.get(k) for k in ("salt", "iterations", "hash", "created", "changed", "tokens")}
        return out

    def merge_passwords(self, incoming) -> int:
        """Peer sync: the most recently changed password wins; same password = share login tokens."""
        if not isinstance(incoming, dict):
            return 0
        n = 0
        with self.cond:
            for person, inc in incoming.items():
                person = pid(person)
                if person not in self.users or not isinstance(inc, dict):
                    continue
                try:
                    inc_changed = int(inc.get("changed", 0) or 0)
                except (TypeError, ValueError):
                    continue
                tokens = [t for t in inc.get("tokens", []) if isinstance(t, str)][-50:]
                clean = {"salt": inc.get("salt"), "iterations": int(inc.get("iterations") or PBKDF2_ITERATIONS),
                         "hash": inc.get("hash") or None, "created": int(inc.get("created", 0) or 0),
                         "changed": inc_changed, "tokens": tokens}
                if clean["hash"] and not isinstance(clean["salt"], str):
                    continue
                cur = self._pw(person)
                if inc_changed <= self.reset_at:
                    continue
                if cur is None or inc_changed > int(cur.get("changed", 0)):
                    self._write_pw(person, clean)
                    n += 1
                elif inc_changed == int(cur.get("changed", 0)) and cur.get("hash") == clean["hash"]:
                    merged = list(dict.fromkeys(cur.get("tokens", []) + tokens))[-50:]
                    if merged != cur.get("tokens", []):
                        cur["tokens"] = merged
                        self._write_pw(person, cur)
                        n += 1
        return n

    def person_for_token(self, token: str):
        if not token or "." not in token:
            return None
        person = pid(token.split(".", 1)[0])
        if person not in self.users:
            return None
        rec = self._pw(person)  # reset => every token is void
        if not rec or not rec.get("hash"):
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        return person if any(hmac.compare_digest(digest, t) for t in rec.get("tokens", [])) else None


def _hash_pw(password: str, salt: str, iterations: int) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), iterations).hex()


def validate_entry(day: str, entry):
    try:
        d = date.fromisoformat(day)
    except (TypeError, ValueError):
        return None
    if d > date.today() + timedelta(days=MAX_FUTURE_DAYS):
        return None
    if not isinstance(entry, dict):
        return None
    try:
        updated = int(entry.get("updated"))
    except (TypeError, ValueError):
        return None
    kind = entry.get("type")
    if kind == "work":
        try:
            start, end = int(entry["start"]), int(entry["end"])
        except (KeyError, TypeError, ValueError):
            return None
        if not (WORK_MIN <= start < end <= WORK_MAX):
            return None
        return {"type": "work", "start": start, "end": end, "updated": updated}
    if kind in ("off", "none"):
        return {"type": kind, "updated": updated}
    return None


def clean_user(rec):
    if not isinstance(rec, dict):
        return None
    name, color = clean_name(rec.get("name")), parse_color(rec.get("color"))
    if not name or not color:
        return None
    try:
        return {"name": name, "color": color, "accent": parse_color(rec.get("accent")) or color,
                "created": int(rec.get("created", 0) or 0), "updated": int(rec.get("updated", 0) or 0)}
    except (TypeError, ValueError):
        return None


CLOCK_STYLES = ("android", "ios")


def clean_debt(rec):
    """A debt record from a device, a peer or disk, or None if it doesn't make sense."""
    if not isinstance(rec, dict) or not isinstance(rec.get("id"), str) or not rec["id"]:
        return None
    try:
        amount = round(float(rec.get("amount")), 2)
        out = {"id": rec["id"][:40], "by": pid(rec.get("by") or ""), "with": pid(rec.get("with") or ""),
               "name": clean_name(rec.get("name"))[:40], "dir": "owe" if rec.get("dir") == "owe" else "owed",
               "amount": amount, "note": " ".join(str(rec.get("note") or "").split())[:140],
               "created": int(rec.get("created", 0) or 0), "updated": int(rec.get("updated", 0) or 0),
               "paid": int(rec.get("paid", 0) or 0), "deleted": int(rec.get("deleted", 0) or 0)}
    except (TypeError, ValueError):
        return None
    if not out["by"] or not (0 < amount < 100_000) or (not out["with"] and not out["name"]):
        return None
    return out


def clean_prefs(rec):
    """Per-account preferences: theme, nicknames for other people, pay rate and rough tax share, clock style, the name
    as printed on schedules (for the photo import)."""
    if not isinstance(rec, dict):
        return None
    try:
        out = {"updated": int(rec.get("updated", 0))}
    except (TypeError, ValueError):
        return None
    theme = str(rec.get("theme", ""))[:64]
    if theme and not all(c.isalnum() or c in "-:#" for c in theme):
        return None
    out["theme"] = theme
    nick = rec.get("nicknames") if isinstance(rec.get("nicknames"), dict) else {}
    out["nicknames"] = {pid(k): clean_name(v) for k, v in list(nick.items())[:50] if clean_name(v)}
    rate = rec.get("hourlyRate")
    try:
        out["hourlyRate"] = round(float(rate), 2) if rate not in (None, "") and 0 < float(rate) < 10_000 else None
    except (TypeError, ValueError):
        out["hourlyRate"] = None
    tax = rec.get("taxRate")
    try:
        out["taxRate"] = round(float(tax), 1) if tax not in (None, "") and 0 <= float(tax) <= 70 else None
    except (TypeError, ValueError):
        out["taxRate"] = None
    out["clockStyle"] = rec.get("clockStyle") if rec.get("clockStyle") in CLOCK_STYLES else "android"
    out["scheduleName"] = clean_name(rec.get("scheduleName"))[:40]
    return out


def clock12(minutes: int) -> str:
    h, m = (minutes // 60) % 24, minutes % 60
    return f"{12 if h % 12 == 0 else h % 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def nice_day(day: str) -> str:
    """"2026-11-30" -> "Mon, Nov 30"."""
    try:
        d = date.fromisoformat(day)
    except ValueError:
        return day
    return f"{d:%a}, {d:%b} {d.day}"


def clean_carpool(rec: dict, users: dict):
    try:
        day = date.fromisoformat(str(rec.get("day")))
    except ValueError:
        return None
    if day > date.today() + timedelta(days=MAX_FUTURE_DAYS):
        return None
    rec = {**rec, "from": pid(rec.get("from"))}
    if rec.get("from") not in users or rec.get("kind") not in ("request", "offer") or rec.get("dir") not in ("to", "from"):
        return None
    to = rec.get("to")
    to = sorted({pid(p) for p in to if pid(p) in users}) if isinstance(to, list) else []
    responses = {}
    for who, ans in (rec.get("responses") or {}).items():
        who = pid(who)
        if who in to and isinstance(ans, dict) and ans.get("answer") in ("yes", "no"):
            responses[who] = {"answer": ans["answer"], "at": int(ans.get("at", 0) or 0)}
    created = int(rec.get("created", 0) or 0)
    return {
        "id": str(rec.get("id"))[:40], "from": rec["from"], "kind": rec["kind"], "day": day.isoformat(),
        "dir": rec["dir"], "to": to, "note": str(rec.get("note") or "")[:140].strip(),
        "created": created, "cancelled": int(rec.get("cancelled", 0) or 0), "responses": responses,
        "updated": int(rec.get("updated", 0) or created),
    }


# ---------------------------------------------------------------------------------------------
# Web push. VAPID needs ES256 (ECDSA on P-256 with SHA-256). The standard library has no ECDSA,
# so this is a small, plain implementation; it only ever signs this server's own short JWTs.
# ---------------------------------------------------------------------------------------------

P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
P256_A = P256_P - 3
P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
P256_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
          0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _ec_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2:
        if (y1 + y2) % P256_P == 0:
            return None
        lam = (3 * x1 * x1 + P256_A) * pow(2 * y1, -1, P256_P) % P256_P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, P256_P) % P256_P
    x3 = (lam * lam - x1 - x2) % P256_P
    return x3, (lam * (x1 - x3) - y1) % P256_P


def _ec_mul(k: int, point=P256_G):
    result = None
    while k:
        if k & 1:
            result = _ec_add(result, point)
        point = _ec_add(point, point)
        k >>= 1
    return result


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def es256_sign(private_key: int, message: bytes) -> bytes:
    """ECDSA P-256 / SHA-256 signature as the 64-byte r||s that JWTs use."""
    e = int.from_bytes(hashlib.sha256(message).digest(), "big")
    while True:
        k = secrets.randbelow(P256_N - 1) + 1
        r = _ec_mul(k)[0] % P256_N
        if r == 0:
            continue
        s = pow(k, -1, P256_N) * (e + r * private_key) % P256_N
        if s:
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def es256_verify(public_point, message: bytes, sig: bytes) -> bool:
    r, s = int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")
    if not (0 < r < P256_N and 0 < s < P256_N):
        return False
    e = int.from_bytes(hashlib.sha256(message).digest(), "big")
    w = pow(s, -1, P256_N)
    pt = _ec_add(_ec_mul(e * w % P256_N), _ec_mul(r * w % P256_N, public_point))
    return pt is not None and pt[0] % P256_N == r


class Vapid:
    def __init__(self, path: str):
        rec = read_json(path, None)
        if not rec or "d" not in rec:
            rec = {"d": "%064x" % (secrets.randbelow(P256_N - 1) + 1)}
            atomic_write_json(path, rec)
        self.d = int(rec["d"], 16)
        x, y = _ec_mul(self.d)
        self.public_point = (x, y)
        self.public_key = b64url(b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big"))

    def auth_header(self, endpoint: str, contact: str) -> str:
        u = urlparse(endpoint)
        header = b64url(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        claims = b64url(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int(time.time()) + 12 * 3600,
                                    "sub": contact}, separators=(",", ":")).encode())
        signing_input = f"{header}.{claims}".encode("ascii")
        jwt = f"{header}.{claims}.{b64url(es256_sign(self.d, signing_input))}"
        return f"vapid t={jwt}, k={self.public_key}"


class PushStore:
    """Web-push subscriptions (one per browser install) and the reminders each one asked for.

    Each reminder carries a `check` so a stale one is dropped instead of sent: a shift reminder only
    fires if that day is still a work day starting at the same time; the weekly prompt only fires if
    that week is still empty. Same rules as the Android app's alarms.
    """

    MAX_ITEMS = 80
    MAX_INBOX = 10

    def __init__(self, data_dir: str, store: "Store"):
        self.path = os.path.join(data_dir, "push.json")
        self.store = store
        self.lock = threading.Lock()
        self.devices = read_json(self.path, {}).get("devices", {})
        for d in self.devices.values():
            if d.get("person"):
                d["person"] = pid(d["person"])
        self.vapid = Vapid(os.path.join(data_dir, "vapid.json"))

    def _save(self) -> None:
        atomic_write_json(self.path, {"devices": self.devices})

    def subscribe(self, device_id: str, person: str, sub: dict) -> str:
        endpoint = str(sub.get("endpoint", ""))
        if not endpoint.startswith("https://"):
            raise ValueError("bad endpoint")
        with self.lock:
            d = self.devices.get(device_id) or {"items": [], "inbox": [], "key": secrets.token_urlsafe(24)}
            if d.get("person") != person:
                d["items"], d["inbox"] = [], []
            d.update(person=person, endpoint=endpoint, updated=now_ms())
            self.devices[device_id] = d
            self._save()
            return d["key"]

    def unsubscribe(self, device_id: str) -> None:
        with self.lock:
            if self.devices.pop(device_id, None) is not None:
                self._save()

    def set_items(self, device_id: str, person: str, items) -> int:
        clean = []
        for it in (items if isinstance(items, list) else [])[: self.MAX_ITEMS]:
            if not isinstance(it, dict):
                continue
            try:
                clean.append({
                    "id": str(it["id"])[:40], "at": int(it["at"]),
                    "until": int(it.get("until") or 0),
                    "title": str(it.get("title", ""))[:120], "body": str(it.get("body", ""))[:400],
                    "check": it.get("check") if isinstance(it.get("check"), dict) else {},
                    "snooze": bool(it.get("snooze", False)),
                })
            except (KeyError, TypeError, ValueError):
                continue
        with self.lock:
            d = self.devices.get(device_id)
            if not d or d.get("person") != person:
                return -1
            # Snoozes are made by the server from a notification button; the app doesn't know them.
            d["items"] = clean + [i for i in d.get("items", []) if i.get("id", "").endswith("~snooze")]
            self._save()
            return len(clean)

    def notify_message(self, msg: dict) -> None:
        """A new inbox message: push it to every browser of the person it's for (unless that
        browser turned carpool notifications off)."""
        with self.lock:
            for d in self.devices.values():
                if d.get("person") == msg.get("to") and d.get("endpoint") and d.get("messages", True):
                    d.setdefault("items", []).append({
                        "id": "msg-" + msg["id"], "at": now_ms(), "until": 0, "title": msg.get("title", ""),
                        "body": msg.get("body", ""), "check": {}, "snooze": False, "message": msg["id"]})
            self._save()

    def read_from_notification(self, device_id: str, key: str, msg_id: str) -> bool:
        """The "Mark as read" button on a notification (the service worker has no login token)."""
        with self.lock:
            d = self._device_for_key(device_id, key)
            person = d.get("person") if d else None
        return bool(person) and self.store.mark_read(person, [msg_id]) >= 0

    def set_messages_enabled(self, device_id: str, person: str, enabled: bool) -> None:
        with self.lock:
            d = self.devices.get(device_id)
            if d and d.get("person") == person and d.get("messages", True) != enabled:
                d["messages"] = enabled
                self._save()

    def enqueue_now(self, device_id: str, person: str, title: str, body: str) -> bool:
        with self.lock:
            d = self.devices.get(device_id)
            if not d or d.get("person") != person:
                return False
            d.setdefault("items", []).append({"id": "test-%d" % now_ms(), "at": now_ms(), "until": 0,
                                              "title": title, "body": body, "check": {}, "snooze": False})
            self._save()
        return True

    def _device_for_key(self, device_id: str, key: str):
        d = self.devices.get(device_id)
        if d and key and hmac.compare_digest(str(d.get("key", "")), str(key)):
            return d
        return None

    def pop_inbox(self, device_id: str, key: str):
        with self.lock:
            d = self._device_for_key(device_id, key)
            if not d or not d.get("inbox"):
                return None
            msg = d["inbox"].pop(0)
            self._save()
            return msg

    def snooze(self, device_id: str, key: str, item_id: str, minutes: int = 15) -> bool:
        with self.lock:
            d = self._device_for_key(device_id, key)
            if not d:
                return False
            src = next((m for m in d.get("sent", []) if m.get("id") == item_id), None)
            if not src:
                return False
            base = item_id.split("~")[0]
            d["items"] = [i for i in d.get("items", []) if i.get("id") != base + "~snooze"]
            d["items"].append({**src, "id": base + "~snooze", "at": now_ms() + minutes * 60_000, "snooze": True})
            self._save()
            return True

    def _still_valid(self, person: str, item: dict, now: int) -> bool:
        if item.get("until") and now >= item["until"]:
            return False
        check = item.get("check") or {}
        days = self.store.people.get(person, {})
        if check.get("type") == "shift":
            e = days.get(str(check.get("day")))
            return bool(e) and e.get("type") == "work" and e.get("start") == check.get("start")
        if check.get("type") == "weekly":
            try:
                start = date.fromisoformat(str(check.get("week")))
            except ValueError:
                return False
            for i in range(7):
                e = days.get((start + timedelta(days=i)).isoformat())
                if e and e.get("type") in ("work", "off"):
                    return False
        return True

    def due(self, now: int):
        """Moves due reminders to their device's inbox. Returns [(device_id, endpoint)] to push."""
        out = []
        with self.lock:
            changed = False
            for dev_id, d in self.devices.items():
                keep = []
                for item in d.get("items", []):
                    if item.get("at", 0) > now:
                        keep.append(item)
                        continue
                    changed = True
                    if now - item.get("at", 0) > 6 * 3600 * 1000 or not self._still_valid(d.get("person"), item, now):
                        continue
                    msg = {k: item[k] for k in ("id", "title", "body")}
                    msg["tag"] = item["id"].split("~")[0]
                    msg["snoozable"] = item["id"].startswith("shift-")
                    if item.get("message"):
                        msg["message"] = item["message"]  # shows a "Mark as read" button
                    d["inbox"] = (d.get("inbox", []) + [msg])[-self.MAX_INBOX:]
                    d["sent"] = (d.get("sent", []) + [{**item, "id": item["id"]}])[-20:]
                    out.append((dev_id, d.get("endpoint")))
                d["items"] = keep
            if changed:
                self._save()
        return out

    def send(self, endpoint: str, contact: str) -> int:
        req = Request(endpoint, data=b"", method="POST", headers={
            "Authorization": self.vapid.auth_header(endpoint, contact),
            "TTL": "21600", "Urgency": "high", "Content-Length": "0",
        })
        try:
            with urlopen(req, timeout=15) as r:
                return r.status
        except HTTPError as e:
            return e.code


def push_loop(push: PushStore, contact: str, verbose: bool) -> None:
    while True:
        try:
            for dev_id, endpoint in push.due(now_ms()):
                status = push.send(endpoint, contact) if endpoint else 0
                if verbose:
                    sys.stderr.write("push %s -> %s\n" % (dev_id[:8], status))
                if status in (404, 410):  # the browser dropped this subscription
                    push.unsubscribe(dev_id)
        except Exception as e:  # network trouble: try again next round
            if verbose:
                sys.stderr.write("push loop: %s\n" % e)
        time.sleep(3)


# ---------------------------------------------------------------------------------------------
# Static files for the web app.
# ---------------------------------------------------------------------------------------------

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".wasm": "application/wasm",
    ".css": "text/css; charset=utf-8", ".json": "application/json",
    ".webmanifest": "application/manifest+json", ".png": "image/png", ".svg": "image/svg+xml",
    ".ico": "image/x-icon", ".txt": "text/plain; charset=utf-8",
}
COMPRESSIBLE = {".html", ".js", ".mjs", ".wasm", ".css", ".json", ".webmanifest", ".svg", ".txt"}


class StaticFiles:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.cache = {}
        self.lock = threading.Lock()

    def resolve(self, url_path: str):
        rel = unquote(url_path).lstrip("/")
        path = os.path.abspath(os.path.join(self.root, rel))
        if path != self.root and not path.startswith(self.root + os.sep):
            return None
        if os.path.isfile(path):
            return path
        # Single-page app: unknown paths without a file extension get index.html.
        if "." not in os.path.basename(rel):
            index = os.path.join(self.root, "index.html")
            return index if os.path.isfile(index) else None
        return None

    def load(self, path: str, want_gzip: bool):
        """Returns (bytes, content_type, gzipped, cache_control)."""
        ext = os.path.splitext(path)[1].lower()
        mtime = os.path.getmtime(path)
        with self.lock:
            hit = self.cache.get(path)
            if not hit or hit[0] != mtime:
                with open(path, "rb") as f:
                    raw = f.read()
                gz = gzip.compress(raw, 9) if ext in COMPRESSIBLE and len(raw) > 512 else None
                hit = (mtime, raw, gz)
                self.cache[path] = hit
        _, raw, gz = hit
        name = os.path.basename(path)
        if name in ("index.html", "sw.js", "manifest.webmanifest") or ext == ".html":
            cache = "no-cache"
        elif "-" in name and ext in (".js", ".wasm", ".css"):  # hashed by the build
            cache = "public, max-age=31536000, immutable"
        else:
            cache = "public, max-age=3600"
        ctype = STATIC_TYPES.get(ext, "application/octet-stream")
        if want_gzip and gz is not None:
            return gz, ctype, True, cache
        return raw, ctype, False, cache


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        # Devices dropping off mid-request (sleep, lost signal, app closed) is normal. Stay quiet.
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
            return
        super().handle_error(request, client_address)


def make_handler(store: Store, verbose: bool, push: "PushStore" = None, static: "StaticFiles" = None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ScheduleZero/1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            if verbose:
                sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

        # ---- helpers ----
        def _send(self, status: int, payload) -> None:
            body = json.dumps(payload).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self._cors()
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionError, TimeoutError, OSError):
                pass  # client went away; nothing to do

        def _cors(self) -> None:
            # The web app on the other server may use this one as its backup. Auth is a bearer
            # token (never cookies), so allowing any origin is safe.
            self.send_header("Access-Control-Allow-Origin", "*")

        def do_OPTIONS(self):
            try:
                self.send_response(204)
                self._cors()
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers",
                                 "Authorization, Content-Type, X-Device-Id, X-Device-Name, X-Platform")
                self.send_header("Access-Control-Max-Age", "86400")
                self.send_header("Content-Length", "0")
                self.end_headers()
            except (ConnectionError, TimeoutError, OSError):
                pass

        def _url(self):
            """The request path without the web address prefix (e.g. /ScheduleZero), so the server
            works whether or not the reverse proxy strips it. Returns None after redirecting
            "/ScheduleZero" to "/ScheduleZero/"."""
            url = urlparse(self.path)
            if BASE_PATH:
                low = url.path.lower()
                if low == BASE_PATH.lower():
                    try:
                        self.send_response(301)
                        self.send_header("Location", url.path + "/" + (("?" + url.query) if url.query else ""))
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    except (ConnectionError, TimeoutError, OSError):
                        pass
                    return None
                if low.startswith(BASE_PATH.lower() + "/"):
                    url = url._replace(path=url.path[len(BASE_PATH):])
            return url

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            limit = MAX_OCR_BODY if self.path.rstrip("/").endswith("/api/ocr") else MAX_BODY
            if length <= 0 or length > limit:
                return {}
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except (ValueError, UnicodeDecodeError):
                return {}

        def _auth(self):
            h = self.headers.get("Authorization", "")
            token = h[7:].strip() if h.startswith("Bearer ") else ""
            person = store.person_for_token(token)
            if person is None:
                self._send(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return person

        def _peer_ok(self) -> bool:
            key = os.environ.get("SZ_PEER_KEY", "")
            given = self.headers.get("X-Peer-Key", "")
            if not key or not hmac.compare_digest(key, given):
                self._send(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
                return False
            return True

        def _device(self, person: str, body: dict = None) -> None:
            body = body or {}
            store.touch_device(
                self.headers.get("X-Device-Id") or body.get("deviceId"),
                person,
                self.headers.get("X-Device-Name") or body.get("deviceName"),
                self.headers.get("X-Platform") or body.get("platform"),
            )

        def _static(self, url, head: bool = False) -> None:
            path = static.resolve(url.path) if static else None
            if not path:
                return self._send(404, {"error": "not found"})
            want_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "")
            body, ctype, gz, cache = static.load(path, want_gzip)
            try:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", cache)
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("X-Content-Type-Options", "nosniff")
                if gz:
                    self.send_header("Content-Encoding", "gzip")
                if os.path.basename(path) == "sw.js":
                    self.send_header("Service-Worker-Allowed", "/")
                self.end_headers()
                if not head:
                    self.wfile.write(body)
            except (ConnectionError, TimeoutError, OSError):
                pass

        def do_HEAD(self):
            url = self._url()
            if url is None:
                return
            if url.path.startswith("/api/"):
                return self._send(405, {"error": "use GET"})
            return self._static(url, head=True)

        # ---- routes ----
        def do_GET(self):
            url = self._url()
            if url is None:
                return
            q = parse_qs(url.query)
            if not url.path.startswith("/api/"):
                return self._static(url)
            if url.path == "/api/ping":
                return self._send(200, {
                    "ok": True, "app": "schedulezero", "protocol": PROTOCOL_VERSION,
                    "version": VERSION, "serverTime": now_ms(),
                    "web": static is not None, "push": push is not None,
                    "users": store.users_public(),
                    # Other servers' own addresses (offered to the web app as a backup).
                    "backups": sorted(store.peer_urls),
                })
            if url.path == "/api/push/key":
                if not push:
                    return self._send(404, {"error": "push disabled"})
                return self._send(200, {"publicKey": push.vapid.public_key})
            if url.path == "/api/push/inbox":
                if not push:
                    return self._send(404, {"error": "push disabled"})
                msg = push.pop_inbox((q.get("device") or [""])[0], (q.get("key") or [""])[0])
                return self._send(200, {"message": msg})
            if url.path == "/api/auth/status":
                person = pid((q.get("person") or [""])[0])
                if person not in store.users:
                    return self._send(400, {"error": "unknown person"})
                return self._send(200, {"person": person, "hasPassword": store.has_password(person)})
            if url.path == "/api/state":
                person = self._auth()
                if not person:
                    return
                self._device(person)
                try:
                    since = int((q.get("since") or ["-1"])[0])
                    wait = min(max(float((q.get("wait") or ["0"])[0]), 0), MAX_WAIT_SECONDS)
                except ValueError:
                    since, wait = -1, 0
                result = store.wait_for_change(since, wait, person) if wait > 0 else (
                    store.snapshot(person) if store.rev > since else
                    {"rev": store.rev, "serverTime": now_ms(), "unchanged": True})
                result["you"] = person
                return self._send(200, result)
            if url.path == "/api/peer/state":
                if not self._peer_ok():
                    return
                return self._send(200, store.snapshot())
            if url.path == "/api/users":
                return self._send(200, {"users": store.users_public(), "serverTime": now_ms(),
                                        "setup": not store.users})
            if url.path == "/api/admin/reset-phrase":
                person = self._auth()
                if not person:
                    return
                if not store.is_owner(person):
                    return self._send(403, {"error": "Only the server's main account can see this."})
                return self._send(200, {"phrase": store.reset_phrase()})
            if url.path == "/api/devices":
                person = self._auth()
                if not person:
                    return
                mine = {k: v for k, v in store.devices.items() if v.get("person") == person}
                return self._send(200, {"devices": mine})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            url = self._url()
            if url is None:
                return
            body = self._body()
            if url.path in ("/api/auth/setup", "/api/auth/login"):
                person = pid(body.get("person", ""))
                password = str(body.get("password", ""))
                if person not in store.users:
                    return self._send(400, {"error": "unknown person"})
                if url.path.endswith("setup"):
                    if len(password) < MIN_PASSWORD_LEN:
                        return self._send(400, {"error": "password too short", "min": MIN_PASSWORD_LEN})
                    try:
                        token = store.set_password(person, password)
                    except PermissionError:
                        return self._send(409, {"error": "password already set"})
                else:
                    token = store.login(person, password)
                    if not token:
                        time.sleep(1.0)  # slow down guessing
                        status = 401 if store.has_password(person) else 404
                        return self._send(status, {"error": "wrong password" if status == 401 else "no password set"})
                self._device(person, body)
                return self._send(200, {"token": token, "person": person})
            if url.path.startswith("/api/push/"):
                return self._push_post(url.path, body)
            if url.path == "/api/peer/merge":
                if not self._peer_ok():
                    return
                applied = store.merge_all(body.get("people"), body.get("carpools"), body.get("messages"),
                                          body.get("prefs"), body.get("users"), body.get("server"),
                                          body.get("debts"), body.get("resetAt"))
                if isinstance(body.get("from"), str) and body["from"].startswith(("http://", "https://")):
                    store.note_peer_url(body["from"][:200])
                applied += store.merge_passwords(body.get("passwords"))
                return self._send(200, {"applied": applied, "rev": store.rev})
            if url.path == "/api/carpool":
                person = self._auth()
                if not person:
                    return
                self._device(person, body)
                action = body.get("action")
                try:
                    if action == "create":
                        rec = store.carpool_create(person, str(body.get("kind")), str(body.get("day")),
                                                   str(body.get("dir")), body.get("to"), str(body.get("note") or ""))
                    elif action == "respond":
                        rec = store.carpool_respond(person, str(body.get("id")), str(body.get("answer")))
                    elif action == "cancel":
                        rec = store.carpool_cancel(person, str(body.get("id")))
                    else:
                        return self._send(400, {"error": "unknown action"})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                return self._send(200, {"carpool": rec, "rev": store.rev, "serverTime": now_ms()})
            if url.path == "/api/users/create":
                try:
                    uid, token = store.create_user(body.get("name"), body.get("color"), body.get("accent"),
                                                   str(body.get("password", "")), body.get("resetPhrase"))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                self._device(uid, body)
                return self._send(200, {"id": uid, "token": token, "users": store.users_public()})
            if url.path == "/api/users/update":
                person = self._auth()
                if not person:
                    return
                try:
                    rec = store.update_user(person, {k: body[k] for k in ("name", "color", "accent") if k in body})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                return self._send(200, {"user": {"id": person, **rec}, "users": store.users_public()})
            if url.path == "/api/ocr":
                person = self._auth()
                if not person:
                    return
                result = read_schedule_photo(str(body.get("image", "")), str(body.get("name", "")),
                                             str(body.get("week", "")))
                return self._send(200 if "error" not in result else 422, result)
            if url.path == "/api/peer/reset":
                if not self._peer_ok():
                    return
                try:
                    at = int(body.get("resetAt", 0))
                except (TypeError, ValueError):
                    at = 0
                if at > store.reset_at:
                    store.wipe(at)
                return self._send(200, {"resetAt": store.reset_at})
            if url.path == "/api/admin/reset":
                person = self._auth()
                if not person:
                    return
                try:
                    at = store.reset_all(person, str(body.get("phrase", "")))
                except PermissionError as e:
                    return self._send(403, {"error": str(e)})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                peers = tell_peers_reset(store, at)
                return self._send(200, {"resetAt": at, "peers": peers})
            if url.path == "/api/inbox/dismiss":
                person = self._auth()
                if not person:
                    return
                ids = [str(i) for i in (body.get("ids") or [])]
                return self._send(200, {"dismissed": store.dismiss_messages(person, ids), "rev": store.rev})
            if url.path == "/api/debts":
                person = self._auth()
                if not person:
                    return
                try:
                    rec = store.debt_save(person, body.get("debt") or {})
                except PermissionError as e:
                    return self._send(403, {"error": str(e)})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
                return self._send(200, {"debt": rec, "rev": store.rev})
            if url.path == "/api/prefs":
                person = self._auth()
                if not person:
                    return
                prefs = store.set_prefs(person, body)
                return self._send(200, {"prefs": prefs, "rev": store.rev, "serverTime": now_ms()})
            if url.path == "/api/inbox/read":
                person = self._auth()
                if not person:
                    return
                ids = body.get("ids")
                n = store.mark_read(person, None if body.get("all") else [str(i) for i in (ids or [])])
                return self._send(200, {"marked": n, "rev": store.rev})
            if url.path == "/api/schedule":
                person = self._auth()
                if not person:
                    return
                self._device(person, body)
                days = body.get("days")
                if not isinstance(days, dict):
                    return self._send(400, {"error": "days must be an object"})
                applied = store.merge_days(person, days, from_device=True)
                return self._send(200, {"applied": applied, "rev": store.rev, "serverTime": now_ms()})
            self._send(404, {"error": "not found"})

        def _push_post(self, path: str, body: dict):
            if not push:
                return self._send(404, {"error": "push disabled"})
            device = str(body.get("deviceId") or self.headers.get("X-Device-Id") or "")[:64]
            if not device:
                return self._send(400, {"error": "deviceId required"})
            if path == "/api/push/snooze":  # from the service worker: inbox key instead of a token
                ok = push.snooze(device, str(body.get("key", "")), str(body.get("id", "")))
                return self._send(200 if ok else 404, {"ok": ok})
            if path == "/api/push/read":  # "Mark as read" on a notification, from the service worker
                ok = push.read_from_notification(device, str(body.get("key", "")), str(body.get("id", "")))
                return self._send(200 if ok else 404, {"ok": ok})
            person = self._auth()
            if not person:
                return
            if path == "/api/push/subscribe":
                sub = body.get("subscription")
                if not isinstance(sub, dict):
                    return self._send(400, {"error": "subscription required"})
                try:
                    key = push.subscribe(device, person, sub)
                except ValueError:
                    return self._send(400, {"error": "bad subscription"})
                return self._send(200, {"key": key})
            if path == "/api/push/unsubscribe":
                push.unsubscribe(device)
                return self._send(200, {"ok": True})
            if path == "/api/push/schedule":
                if "messages" in body:
                    push.set_messages_enabled(device, person, bool(body.get("messages")))
                n = push.set_items(device, person, body.get("items"))
                if n < 0:
                    return self._send(404, {"error": "not subscribed"})
                return self._send(200, {"scheduled": n})
            if path == "/api/push/test":
                ok = push.enqueue_now(device, person, "Test reminder",
                                      "This is what a shift reminder will look like.")
                return self._send(200 if ok else 404, {"ok": ok})
            self._send(404, {"error": "not found"})

    return Handler


def reset_passwords(store: Store, spec: str) -> None:
    """SZ_RESET_PASSWORDS=Name1,Name2 (names or ids) resets those passwords once, for servers without a shell (TrueNAS):
    set it, save, and it happens on start. It runs again only if the value changes, so it can stay set.
    Add anything to repeat it, e.g. "Name #2". Schedules are kept."""
    spec = spec.strip()
    marker = os.path.join(store.dir, "password-resets-done.txt")
    try:
        with open(marker, encoding="utf-8") as f:
            if f.read().strip() == spec:
                return
    except FileNotFoundError:
        pass
    if not spec:
        return
    for w in [w.strip() for w in spec.split(",") if w.strip()]:
        w = w.split(" #")[0].strip()
        p = pid(w) if pid(w) in store.users else next(
            (u for u, r in store.users.items() if r["name"].lower() == w.lower()), pid(w.split(" ")[0]))
        if p in store.users:
            try:
                store.reset_password(p)
                print(f"password reset: {p}", flush=True)
            except FileNotFoundError:
                pass
    with open(marker, "w", encoding="utf-8") as f:
        f.write(spec)


# ---------------------------------------------------------------------------------------------
# Experimental: read a photo of a printed weekly schedule with Tesseract (`tesseract` must be
# installed; it is in the Docker image). Built around grid timesheets: a name column, one column
# per day, cells like "5:00PM - 10:00PM (4.5)" or "--". Light grey headers often don't survive
# OCR, so the days come from the grid itself (the columns of shift cells) plus a "Start Date"
# line or the header dates when they can be read. Names are matched loosely (OCR garbles them).
# ---------------------------------------------------------------------------------------------

import difflib
import re as _re
import subprocess

MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
OFF_WORDS = {"off", "rdo", "x", "vac", "vacation", "pto", "req", "requested", "-", "--", "—", "closed"}
_TIME_RE = _re.compile(r"\d{1,2}(:\d{2})?\s*([ap]\.?m?\.?)?", _re.I)
_HOURS_RE = _re.compile(r"\((\d{1,2}(?:[.,]\d{1,2})?)\)")
_DASHY = set("-–—=_~|.,:;'\"`")


def _tesseract_words(image_bytes: bytes, psm: str = "6", threshold: str = "2"):
    """Words with boxes: [{"text", "x", "y", "w", "h", "line"}]."""
    try:
        r = subprocess.run(["tesseract", "stdin", "stdout", "--psm", psm, "-c", "thresholding_method=" + threshold, "tsv"],
                           input=image_bytes, capture_output=True, timeout=90)
    except FileNotFoundError:
        raise RuntimeError("This server can't read photos yet (Tesseract isn't installed).")
    except subprocess.TimeoutExpired:
        raise RuntimeError("Reading the photo took too long.")
    words = []
    for row in r.stdout.decode("utf-8", "replace").splitlines()[1:]:
        f = row.split("\t")
        if len(f) < 12 or not f[11].strip():
            continue
        try:
            x, y, w, h = int(f[6]), int(f[7]), int(f[8]), int(f[9])
        except ValueError:
            continue
        words.append({"text": f[11].strip(), "x": x, "y": y, "w": w, "h": h, "line": (psm, threshold, f[2], f[3], f[4])})
    return words


def _date_from(text: str, year: int):
    t = text.lower().strip(".,")
    m = _re.fullmatch(r"(\d{1,2})[/\-.](\d{1,2})(?:[/\-.](\d{2,4}))?", t)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else year
        y = y + 2000 if y < 100 else y
        try:
            return date(y, mo, d)
        except ValueError:
            return None
    return None


def _fix_time_token(t: str) -> str:
    """Common OCR slips in times: "14:30AM"/"40:00AM" (a 1 read as 4), "10:008M" (A read as 8)."""
    t = _re.sub(r"(\d:\d\d)8m", r"\1am", t)
    t = _re.sub(r"(\d:\d\d)[5s]m", r"\1am", t)

    def one(m):
        s = m.group(0)
        if int(m.group(1)) > 12:
            if s[0] == "4":
                return "1" + s[1:]
            if s[1] == "4":
                return s[0] + "1" + s[2:]
        return s
    return _re.sub(r"(\d{2}):\d\d[ap]", one, t)


def _parse_shift(text: str):
    """"4p-12a", "4:00 PM - 12:30 AM", "16:00-24:00", "1600-0030", "5-10", "11-4" -> (start, end)
    in work-day minutes, "off", or None."""
    t = text.lower().replace(" ", "").replace("to", "-")
    t = _HOURS_RE.sub("", t)
    t = _re.sub(r"[–—=«»~]+", "-", t)
    t = _fix_time_token(t)
    if t.strip(".") in OFF_WORDS or t.startswith("off") or (t and set(t) <= _DASHY):
        return "off"
    if not _re.search(r"\d", t):
        return "off"  # dashes and specks the OCR turned into letters
    m = _re.search(r"(\d{1,4})(?::?(\d{2}))?([ap])?m?\.?-+(\d{1,4})(?::?(\d{2}))?([ap])?m?", t)
    if not m:  # the dash got lost: "5:00pm12:30am"
        m = _re.search(r"(\d{1,2}):(\d{2})([ap])m?\W*(\d{1,2}):(\d{2})([ap])m?", t)
    if not m:
        return None

    def split(h, mi):
        h, mi = int(h), int(mi or 0)
        if h >= 100 and mi == 0:  # "1600"
            h, mi = h // 100, h % 100
        return h, mi

    sh, sm = split(m.group(1), m.group(2))
    eh, em = split(m.group(4), m.group(5))
    sap, eap = m.group(3), m.group(6)
    if sh > 24 or eh > 24 or sm > 59 or em > 59:
        return None

    def to24(h, ap):
        return h % 12 + (12 if ap == "p" else 0)

    if sh > 12 or eh > 12:  # 24-hour clock
        start, end = sh * 60 + sm, eh * 60 + em
    else:
        if not sap and not eap:
            # Bare hours. "11-4" / "10:30-5": morning to afternoon. "5-10" / "4-12": afternoon on.
            if 5 <= sh <= 11 and (eh < sh or eh == 12):
                sap, eap = "a", "p"
            else:
                sap = eap = "p"
                if eh == 12 or eh < sh:
                    eap = "a"
        elif not sap:
            sap = eap if to24(sh, eap) * 60 + sm < to24(eh, eap) * 60 + em else ("a" if eap == "p" else "p")
        elif not eap:
            eap = sap if to24(eh, sap) * 60 + em > to24(sh, sap) * 60 + sm else ("a" if sap == "p" else "p")
        start, end = to24(sh, sap) * 60 + sm, to24(eh, eap) * 60 + em
    if end <= start:
        end += 24 * 60
    if not (WORK_MIN <= start < end <= WORK_MAX):
        return None
    return start, end


def _norm(s: str) -> str:
    return _re.sub(r"[^a-z]", "", s.lower())


def _name_score(name: str, row_words) -> float:
    """How well the start of a row reads as `name` (0..1), forgiving OCR mistakes."""
    lead = []
    for w in row_words:
        if _re.search(r"\d", w["text"]):
            break
        lead.append(w["text"])
        if len(lead) >= 4:
            break
    if not lead:
        return 0.0
    want = [_norm(p) for p in _re.split(r"[\s,]+", name) if _norm(p)]
    got = [_norm(x) for x in lead if _norm(x)]
    if not want or not got:
        return 0.0
    whole = difflib.SequenceMatcher(None, "".join(want), "".join(got)).ratio()
    parts = sum(max(difflib.SequenceMatcher(None, p, g).ratio() for g in got) for p in want) / len(want)
    return max(whole, parts)


def _rows(words):
    lines = {}
    for w in words:
        lines.setdefault(w["line"], []).append(w)
    rows = [sorted(ws, key=lambda w: w["x"]) for ws in lines.values()]
    return sorted(rows, key=lambda ws: min(w["y"] for w in ws))


def _band(words, rows, row):
    """Every word on the same printed row as `row` (photos are a little tilted, and Tesseract
    sometimes puts a row's name and its times on different lines)."""
    def yc(w):
        return w["y"] + w["h"] / 2
    slopes = []
    for ws in rows:
        if len(ws) >= 5 and ws[-1]["x"] - ws[0]["x"] > 1000:
            n = len(ws)
            mx = sum(w["x"] for w in ws) / n
            my = sum(yc(w) for w in ws) / n
            var = sum((w["x"] - mx) ** 2 for w in ws)
            if var:
                slopes.append(sum((w["x"] - mx) * (yc(w) - my) for w in ws) / var)
    slope = sorted(slopes)[len(slopes) // 2] if slopes else 0.0
    ys = sorted(sum(yc(w) for w in ws) / len(ws) for ws in rows if len(ws) >= 5)
    gaps = sorted(b - a for a, b in zip(ys, ys[1:]) if b - a > 25)
    pitch = gaps[len(gaps) // 2] if gaps else 80
    x0, y0 = row[0]["x"], yc(row[0])
    band = [w for w in words if w in row or abs(yc(w) - (y0 + slope * (w["x"] - x0))) < pitch * 0.5]
    if len(_cells(sorted(band, key=lambda w: w["x"]))) < 2:
        # The name sits off its row's line: take the nearest line of times that has no name of its own.
        def off(ws):
            return abs(sum(yc(w) - slope * (w["x"] - x0) for w in ws) / len(ws) - y0)
        near = [ws for ws in rows if ws is not row and len(_cells(ws)) >= 2 and off(ws) < pitch * 0.9
                and not any(c.isalpha() and len(c) > 2 for c in [ws[0]["text"]])]
        if near:
            band += [w for w in min(near, key=off) if w not in band]
    return sorted(band, key=lambda w: w["x"])


def _cells(row):
    """Shift cells in a row: [(centre x, text)], each ending at an hours count like "(4.5)", or a
    time range written without one."""
    out, cur = [], []
    for w in row:
        if _re.search(r"\d", w["text"]) or w["text"] in ("-", "–", "—") or cur:
            cur.append(w)
        if _HOURS_RE.search(w["text"]):
            if any(_re.search(r"\d:\d\d", c["text"]) for c in cur):
                out.append(((cur[0]["x"] + cur[-1]["x"] + cur[-1]["w"]) / 2, " ".join(c["text"] for c in cur)))
            cur = []
        elif cur and not _re.search(r"[\d:apm-]", w["text"].lower()):
            cur = []
    return out


def _columns(rows, header):
    """Centre x of each day column (Monday first) and the column spacing."""
    xs = sorted(x for r in rows for x, _ in _cells(r))
    if header:  # dates read from the header
        return [x for x, _ in header], None
    if len(xs) < 3:
        return [], None
    clusters = [[xs[0]]]
    for x in xs[1:]:
        if x - clusters[-1][-1] < 120:
            clusters[-1].append(x)
        else:
            clusters.append([x])
    clusters = [c for c in clusters if len(c) >= 2] or clusters
    centres = [sum(c) / len(c) for c in clusters]
    if len(centres) < 2:
        return centres, None
    diffs = [b - a for a, b in zip(centres, centres[1:])]
    d_min = min(diffs)
    pitch = sorted(d / max(1, round(d / d_min)) for d in diffs)[len(diffs) // 2]
    first = centres[0]
    return [first + i * pitch for i in range(7)], pitch


def _week_start(words, week_hint: date) -> date:
    """Monday of the week on the sheet: a "Start Date: Monday, November 23, 2026" line, else the
    week the app asked about."""
    text = " ".join(w["text"] for w in sorted(words, key=lambda w: (w["line"], w["x"])))
    m = _re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", text.lower())
    if m:
        try:
            d = date(int(m.group(3)), MONTHS[m.group(1)], int(m.group(2)))
            return d - timedelta(days=d.weekday())
        except ValueError:
            pass
    m = _re.search(r"start\w*\s*date\W+(\d{1,2}/\d{1,2}/\d{2,4})", text.lower())
    if m:
        d = _date_from(m.group(1), week_hint.year)
        if d:
            return d - timedelta(days=d.weekday())
    return week_hint - timedelta(days=week_hint.weekday())


def parse_schedule_words(words, name: str, week_hint: date):
    """The core of the photo import, separate from Tesseract so it can be tested."""
    if not _norm(name):
        return {"error": "Enter your name as it's printed on the schedule."}
    rows = _rows(words)
    year = week_hint.year
    # Header dates, when the OCR could read them.
    header = []
    for ws in rows:
        found = [(w["x"] + w["w"] / 2, _date_from(w["text"], year)) for w in ws]
        found = [(x, d) for x, d in found if d]
        if len(found) >= 4:
            header = found
            break
    monday = header[0][1] - timedelta(days=header[0][1].weekday()) if header else _week_start(words, week_hint)
    if not header:  # weekday names instead of dates
        for ws in rows:
            found = [(w["x"] + w["w"] / 2, w["text"].lower()[:3]) for w in ws if w["text"].lower()[:3] in WEEKDAYS]
            if len(found) >= 3:
                header = [(x, monday + timedelta(days=WEEKDAYS.index(d))) for x, d in found]
                break
    cols, pitch = _columns(rows, header)
    if not cols:
        return {"error": "Couldn't find the days on the schedule. Try a sharper, straight-on photo of the whole week."}
    if pitch is None:
        pitch = (cols[-1] - cols[0]) / max(1, len(cols) - 1) if len(cols) > 1 else 400
    dates = [d for _, d in header] if header else [monday + timedelta(days=i) for i in range(len(cols))]
    # The row with the name.
    best, best_score = None, 0.0
    for ws in rows:
        sc = _name_score(name, ws)
        if sc > best_score:
            best, best_score = ws, sc
    if not best or best_score < 0.6:
        return {"error": f"Couldn't find \"{name}\" on the schedule. Check it's spelled like on the paper."}
    best = _band(words, rows, best)
    # Each day: the words of that row under the day's column.
    first_day_x = cols[0] - pitch / 2
    days = {}
    for cx, d in zip(cols, dates):
        ws = [w for w in best if abs(w["x"] + w["w"] / 2 - cx) < pitch * 0.55 and w["x"] + w["w"] > first_day_x]
        # A cell that ran into the next column ("5:30PM-12:30AM(6.5)") still starts in this one.
        ws += [w for w in best if w not in ws and cx - pitch / 2 <= w["x"] < cx and len(w["text"]) > 12]
        ws.sort(key=lambda w: w["x"])
        text = " ".join(w["text"] for w in ws).strip()
        # Specks between the times often come out as short words ("SS", "RES"): leave those out.
        core = " ".join(w["text"] for w in ws if _re.search(r"[\d\-–—=]", w["text"])
                        or _re.fullmatch(r"[ap]\.?m\.?", w["text"].lower()))
        parsed = (_parse_shift(core) if core else None) or (_parse_shift(text) if text else "off")
        if parsed == "off":
            days[d.isoformat()] = {"type": "off", "text": text or "blank"}
        elif parsed:
            days[d.isoformat()] = {"type": "work", "start": parsed[0], "end": parsed[1], "text": text}
        else:
            days[d.isoformat()] = {"type": "unknown", "text": text}
    return {"days": days, "row": " ".join(w["text"] for w in best), "score": round(best_score, 2)}


def read_schedule_photo(image_b64: str, name: str, week: str) -> dict:
    if not name.strip():
        return {"error": "Enter your name as it's printed on the schedule."}
    try:
        image = base64.b64decode(image_b64.split(",")[-1], validate=False)
    except (ValueError, TypeError):
        return {"error": "That photo couldn't be read."}
    try:
        week_hint = date.fromisoformat(week) if week else date.today() + timedelta(days=7)
    except ValueError:
        week_hint = date.today() + timedelta(days=7)
    # Reading modes see different parts of a photo well: use whichever finds the name best.
    best, err = None, None
    for psm, threshold in (("6", "2"), ("4", "2"), ("6", "0")):
        if best and best["score"] >= 0.9 and all(d["type"] != "unknown" for d in best["days"].values()):
            break
        try:
            words = _tesseract_words(image, psm, threshold)
        except RuntimeError as e:
            return {"error": str(e)}
        if not words:
            continue
        r = parse_schedule_words(words, name, week_hint)
        if "error" in r:
            err = err or r
            continue
        worked = sum(1 for d in r["days"].values() if d["type"] != "unknown")
        if best is None or (r["score"], worked) > (best["score"], sum(1 for d in best["days"].values() if d["type"] != "unknown")):
            best = r
    if best:
        return best
    return err or {"error": "No text found in the photo. Try a sharper, straight-on photo."}


def tell_peers_reset(store: Store, at: int) -> dict:
    """Passes "reset all data" on to the other servers right away. One that can't be reached
    resets itself on the next sync (it sees the newer reset time)."""
    out = {}
    for base in store.peers:
        try:
            req = Request(base.rstrip("/") + "/api/peer/reset", data=json.dumps({"resetAt": at}).encode("utf-8"),
                          method="POST", headers={"X-Peer-Key": store.peer_key, "Content-Type": "application/json"})
            with urlopen(req, timeout=10) as r:
                r.read()
            out[base] = True
        except Exception:
            out[base] = False
    return out


def peer_sync_loop(store: Store, peers, key: str, interval: float, verbose: bool) -> None:
    """Pull every peer's schedules, merge them, then push ours. Failures are expected and silent."""
    while True:
        for base in peers:
            try:
                req = Request(base.rstrip("/") + "/api/peer/state", headers={"X-Peer-Key": key})
                with urlopen(req, timeout=15) as r:
                    theirs = json.loads(r.read().decode("utf-8"))
                store.merge_all(theirs.get("people"), theirs.get("carpools"), theirs.get("messages"),
                                theirs.get("prefs"), theirs.get("users"), theirs.get("server"),
                                theirs.get("debts"), theirs.get("resetAt"))
                store.merge_passwords(theirs.get("passwords"))
                snap = store.snapshot()
                body = {k: snap[k] for k in ("people", "carpools", "messages", "passwords", "prefs", "users",
                                             "server", "debts", "resetAt")}
                if os.environ.get("SZ_PUBLIC_URL"):
                    body["from"] = os.environ["SZ_PUBLIC_URL"]
                mine = json.dumps(body).encode("utf-8")
                req = Request(base.rstrip("/") + "/api/peer/merge", data=mine, method="POST",
                              headers={"X-Peer-Key": key, "Content-Type": "application/json"})
                with urlopen(req, timeout=15) as r:
                    r.read()
            except Exception as e:  # unreachable / not set up yet / wrong key: just try again later
                if verbose:
                    sys.stderr.write("peer %s: %s\n" % (base, e))
        time.sleep(interval)


def main():
    ap = argparse.ArgumentParser(description="ScheduleZero sync server")
    ap.add_argument("--host", default=os.environ.get("SZ_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("SZ_PORT", "8787")))
    ap.add_argument("--data", default=os.environ.get("SZ_DATA", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")))
    ap.add_argument("--verbose", action="store_true", help="log every request")
    ap.add_argument("--cert", default=os.environ.get("SZ_CERT"), help="TLS certificate (PEM) to serve HTTPS directly")
    ap.add_argument("--key", default=os.environ.get("SZ_KEY"), help="TLS private key (PEM)")
    ap.add_argument("--web", default=os.environ.get("SZ_WEB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")),
                    help="folder with the built web app (served at /). Missing folder = sync-only server")
    ap.add_argument("--base", default=os.environ.get("SZ_BASE_PATH", ""),
                    help="web address prefix, e.g. /ScheduleZero (works whether or not the proxy strips it)")
    ap.add_argument("--set-owner", metavar="PERSON", help="make PERSON the main account (may reset all data) and exit")
    ap.add_argument("--reset-password", metavar="PERSON",
                    help="forget PERSON's password (on every server after the next sync) and exit")
    args = ap.parse_args()

    if args.set_owner:
        try:
            print("Owner:", Store(args.data).set_owner(args.set_owner))
        except ValueError as e:
            sys.exit(str(e))
        return

    if args.reset_password:
        st = Store(args.data)
        who = pid(args.reset_password)
        if who not in st.users:
            match = [u for u, r in st.users.items() if r["name"].lower() == args.reset_password.lower()]
            if not match:
                sys.exit("unknown person: " + args.reset_password)
            who = match[0]
        st.reset_password(who)
        print(f"Password for {who} reset. Their devices will ask for a new one.")
        return

    global BASE_PATH
    BASE_PATH = ("/" + args.base.strip("/")) if args.base.strip("/") else ""
    store = Store(args.data)
    reset_passwords(store, os.environ.get("SZ_RESET_PASSWORDS", ""))
    push = PushStore(store.dir, store) if os.environ.get("SZ_PUSH", "1") != "0" else None
    if push:
        store.on_new_message = push.notify_message
    static = StaticFiles(args.web) if os.path.isfile(os.path.join(args.web, "index.html")) else None
    server = QuietServer((args.host, args.port), make_handler(store, args.verbose, push, static))
    if push:
        contact = os.environ.get("SZ_PUSH_CONTACT", "https://github.com/KayonAIOSS/ScheduleZeroWeb")
        threading.Thread(target=push_loop, args=(push, contact, args.verbose), daemon=True).start()
    scheme = "http"
    if args.cert and args.key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(args.cert, args.key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        scheme = "https"

    peers = [p.strip() for p in os.environ.get("SZ_PEERS", "").split(",") if p.strip()]
    peer_key = os.environ.get("SZ_PEER_KEY", "")
    store.peers, store.peer_key = (peers, peer_key) if peer_key else ([], "")
    # Servers from before owners existed: SZ_OWNER names the account that may reset all data.
    if os.environ.get("SZ_OWNER") and not store.server.get("owner"):
        try:
            store.set_owner(os.environ["SZ_OWNER"])
        except ValueError as e:
            sys.stderr.write(str(e) + "\n")
    if peers and peer_key:
        interval = float(os.environ.get("SZ_PEER_INTERVAL", "20"))
        threading.Thread(target=peer_sync_loop, args=(store, peers, peer_key, interval, args.verbose), daemon=True).start()

    print(f"ScheduleZero server {VERSION} on {scheme}://{args.host}:{args.port}  data={store.dir}"
          + (f"  web={static.root}" if static else "  (sync only, no web app)")
          + (f"  peers={','.join(peers)}" if peers and peer_key else ""), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
