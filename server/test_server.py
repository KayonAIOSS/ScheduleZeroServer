#!/usr/bin/env python3
"""Tests for schedulezero_server.py. Run: python3 test_server.py   (standard library only)."""

import base64
import gzip
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import schedulezero_server as sz  # noqa: E402


def make_users(store, ids=("ann", "ben", "cat")):
    for i, u in enumerate(ids):
        store.users[u] = {"name": u.capitalize(), "color": "#FF0000", "accent": "#FF0000", "created": i, "updated": 1}
        store.people.setdefault(u, {})


def TStore(d):
    """A store that already has the three test users."""
    st = sz.Store(d)
    make_users(st)
    return st


def unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class CurveTests(unittest.TestCase):
    def test_generator_on_curve_and_order(self):
        x, y = sz.P256_G
        self.assertEqual((y * y - (x ** 3 + sz.P256_A * x + sz.P256_B)) % sz.P256_P, 0)
        self.assertIsNone(sz._ec_mul(sz.P256_N))

    def test_sign_verify(self):
        d = 0x1234567890ABCDEF
        pub = sz._ec_mul(d)
        sig = sz.es256_sign(d, b"hello")
        self.assertEqual(len(sig), 64)
        self.assertTrue(sz.es256_verify(pub, b"hello", sig))
        self.assertFalse(sz.es256_verify(pub, b"hellO", sig))

    def test_vapid_header(self):
        tmp = tempfile.mkdtemp()
        try:
            v = sz.Vapid(os.path.join(tmp, "vapid.json"))
            again = sz.Vapid(os.path.join(tmp, "vapid.json"))
            self.assertEqual(v.public_key, again.public_key)  # stable across restarts
            self.assertEqual(len(unb64(v.public_key)), 65)
            h = v.auth_header("https://web.push.apple.com/abc", "https://example.com")
            self.assertTrue(h.startswith("vapid t="))
            jwt = h[len("vapid t="):].split(",")[0]
            head, claims, sig = jwt.split(".")
            c = json.loads(unb64(claims))
            self.assertEqual(c["aud"], "https://web.push.apple.com")
            self.assertTrue(sz.es256_verify(v.public_point, f"{head}.{claims}".encode(), unb64(sig)))
        finally:
            shutil.rmtree(tmp)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        web = os.path.join(cls.tmp, "web")
        os.makedirs(web)
        with open(os.path.join(web, "index.html"), "w") as f:
            f.write("<!doctype html><title>SZ</title>" + "x" * 2000)
        with open(os.path.join(web, "app-abc123.wasm"), "wb") as f:
            f.write(b"\0asm" + b"\1" * 3000)
        with open(os.path.join(cls.tmp, "secret.txt"), "w") as f:
            f.write("nope")
        sz.BASE_PATH = "/ScheduleZero"
        cls.store = TStore(os.path.join(cls.tmp, "data"))
        cls.push = sz.PushStore(cls.store.dir, cls.store)
        cls.store.on_new_message = cls.push.notify_message
        static = sz.StaticFiles(web)
        cls.httpd = sz.QuietServer(("127.0.0.1", 0), sz.make_handler(cls.store, False, cls.push, static))
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.tmp)

    def req(self, method, path, body=None, token=None, headers=None):
        h = {"X-Device-Id": "dev-1", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        if token:
            h["Authorization"] = "Bearer " + token
        try:
            with urlopen(Request(self.base + path, data=data, method=method, headers=h), timeout=10) as r:
                return r.status, r.read(), r.headers
        except HTTPError as e:
            return e.code, e.read(), e.headers

    def token(self, person="cat"):
        st, raw, _ = self.req("GET", "/api/auth/status?person=" + person)
        has = json.loads(raw)["hasPassword"]
        st, raw, _ = self.req("POST", "/api/auth/login" if has else "/api/auth/setup",
                              {"person": person, "password": "secret1", "deviceId": "dev-1"})
        self.assertEqual(st, 200)
        return json.loads(raw)["token"]

    def test_static_index_spa_and_gzip(self):
        st, body, h = self.req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"<title>SZ</title>", body)
        self.assertEqual(h["Cache-Control"], "no-cache")
        st, body, _ = self.req("GET", "/week/next")  # SPA route
        self.assertIn(b"<title>SZ</title>", body)
        st, body, h = self.req("GET", "/app-abc123.wasm", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(h["Content-Type"], "application/wasm")
        self.assertEqual(h["Content-Encoding"], "gzip")
        self.assertIn("immutable", h["Cache-Control"])
        self.assertTrue(gzip.decompress(body).startswith(b"\0asm"))

    def test_static_blocks_traversal_and_missing(self):
        self.assertEqual(self.req("GET", "/../secret.txt")[0], 404)
        self.assertEqual(self.req("GET", "/%2e%2e/secret.txt")[0], 404)
        self.assertEqual(self.req("GET", "/missing.js")[0], 404)
        self.assertEqual(self.req("GET", "/api/nothing")[0], 404)

    def test_ping(self):
        st, raw, _ = self.req("GET", "/api/ping")
        p = json.loads(raw)
        self.assertTrue(p["web"] and p["push"])
        self.assertEqual(p["version"], sz.VERSION)

    def test_schedule_roundtrip(self):
        t = self.token("ann")
        day = date.today().isoformat()
        st, raw, _ = self.req("POST", "/api/schedule", {"days": {day: {"type": "work", "start": 960, "end": 1440, "updated": 5}}}, t)
        self.assertEqual(json.loads(raw)["applied"], 1)
        st, raw, _ = self.req("GET", "/api/state?since=-1&wait=0", token=t)
        self.assertEqual(json.loads(raw)["people"]["ann"][day]["start"], 960)

    def test_later_edit_wins_even_if_older_one_uploads_last(self):
        """Phone A edits offline at 10:00; phone B edits the same day online at 10:05;
        A reconnects at 10:10 and uploads. B's later edit must stay."""
        t = self.token("ben")
        day = (date.today() + timedelta(days=3)).isoformat()
        now = sz.now_ms()
        a_edit = {"type": "off", "updated": now - 10 * 60_000}
        b_edit = {"type": "work", "start": 1000, "end": 1400, "updated": now - 5 * 60_000}
        st, raw, _ = self.req("POST", "/api/schedule", {"days": {day: b_edit}}, t)
        self.assertEqual(json.loads(raw)["applied"], 1)
        st, raw, _ = self.req("POST", "/api/schedule", {"days": {day: a_edit}}, t)
        self.assertEqual(json.loads(raw)["applied"], 0)
        self.assertIn("serverTime", json.loads(raw))
        st, raw, _ = self.req("GET", "/api/state?since=-1&wait=0", token=t)
        self.assertEqual(json.loads(raw)["people"]["ben"][day]["start"], 1000)

    def test_device_clock_in_future_is_clamped(self):
        t = self.token("ben")
        day = (date.today() + timedelta(days=4)).isoformat()
        future = sz.now_ms() + 24 * 3600 * 1000  # phone clock a day ahead
        self.req("POST", "/api/schedule", {"days": {day: {"type": "off", "updated": future}}}, t)
        st, raw, _ = self.req("GET", "/api/state?since=-1&wait=0", token=t)
        self.assertLessEqual(json.loads(raw)["people"]["ben"][day]["updated"], sz.now_ms())
        # So a normal edit made a minute later still wins.
        later = {"type": "work", "start": 900, "end": 1300, "updated": sz.now_ms() + 1000}
        st, raw, _ = self.req("POST", "/api/schedule", {"days": {day: later}}, t)
        self.assertEqual(json.loads(raw)["applied"], 1)

    def test_push_flow(self):
        t = self.token("cat")
        st, raw, _ = self.req("GET", "/api/push/key")
        self.assertEqual(len(unb64(json.loads(raw)["publicKey"])), 65)
        sub = {"endpoint": "https://push.example.invalid/abc", "keys": {"p256dh": "x", "auth": "y"}}
        self.assertEqual(self.req("POST", "/api/push/subscribe", {"deviceId": "dev-1", "subscription": {"endpoint": "http://bad"}}, t)[0], 400)
        st, raw, _ = self.req("POST", "/api/push/subscribe", {"deviceId": "dev-1", "subscription": sub}, t)
        key = json.loads(raw)["key"]

        day = date.today() + timedelta(days=1)
        self.req("POST", "/api/schedule", {"days": {day.isoformat(): {"type": "work", "start": 1000, "end": 1400, "updated": 9}}}, t)
        now = sz.now_ms()
        items = [
            {"id": "shift-" + day.isoformat(), "at": now - 1000, "until": now + 10 ** 7,
             "title": "Work at 4:40 PM", "body": "Leave by 4:10 PM",
             "check": {"type": "shift", "day": day.isoformat(), "start": 1000}},
            # Stale: the day now starts at 1000, not 960, so this must be dropped.
            {"id": "shift-stale", "at": now - 1000, "title": "old", "body": "",
             "check": {"type": "shift", "day": day.isoformat(), "start": 960}},
            {"id": "later", "at": now + 10 ** 8, "title": "later", "body": ""},
        ]
        st, raw, _ = self.req("POST", "/api/push/schedule", {"deviceId": "dev-1", "items": items}, t)
        self.assertEqual(json.loads(raw)["scheduled"], 3)
        due = self.push.due(sz.now_ms())
        self.assertEqual(due, [("dev-1", sub["endpoint"])])
        st, raw, _ = self.req("GET", "/api/push/inbox?device=dev-1&key=wrong")
        self.assertIsNone(json.loads(raw)["message"])
        st, raw, _ = self.req("GET", "/api/push/inbox?device=dev-1&key=" + key)
        msg = json.loads(raw)["message"]
        self.assertEqual(msg["title"], "Work at 4:40 PM")
        self.assertTrue(msg["snoozable"])
        self.assertIsNone(json.loads(self.req("GET", "/api/push/inbox?device=dev-1&key=" + key)[1])["message"])

        # Snooze from the notification button: comes back 15 minutes later, and survives a re-upload.
        st, raw, _ = self.req("POST", "/api/push/snooze", {"deviceId": "dev-1", "key": key, "id": msg["id"]})
        self.assertEqual(st, 200)
        self.req("POST", "/api/push/schedule", {"deviceId": "dev-1", "items": []}, t)
        self.assertEqual(self.push.due(sz.now_ms() + 16 * 60_000), [("dev-1", sub["endpoint"])])

        # Weekly prompt only when the week is still empty.
        week = date.today() + timedelta(days=60)
        self.req("POST", "/api/push/schedule", {"deviceId": "dev-1", "items": [
            {"id": "weekly", "at": sz.now_ms() - 1, "title": "Next week", "body": "",
             "check": {"type": "weekly", "week": week.isoformat()}}]}, t)
        self.assertEqual(len(self.push.due(sz.now_ms())), 1)
        self.req("POST", "/api/schedule", {"days": {week.isoformat(): {"type": "off", "updated": 9}}}, t)
        self.req("POST", "/api/push/schedule", {"deviceId": "dev-1", "items": [
            {"id": "weekly", "at": sz.now_ms() - 1, "title": "Next week", "body": "",
             "check": {"type": "weekly", "week": week.isoformat()}}]}, t)
        self.assertEqual(self.push.due(sz.now_ms()), [])

        self.assertEqual(self.req("POST", "/api/push/test", {"deviceId": "dev-1"}, t)[0], 200)
        self.assertEqual(len(self.push.due(sz.now_ms())), 1)

    def test_push_send_headers(self):
        got = {}

        class Capture(BaseHTTPRequestHandler):
            def do_POST(self):
                got.update({k.lower(): v for k, v in self.headers.items()})
                self.send_response(201)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Capture)
        threading.Thread(target=srv.handle_request, daemon=True).start()
        status = self.push.send("http://127.0.0.1:%d/push/x" % srv.server_address[1], "https://example.com")
        srv.server_close()
        self.assertEqual(status, 201)
        self.assertTrue(got["authorization"].startswith("vapid t="))
        self.assertEqual(got["ttl"], "21600")

    # ---- web address prefix, CORS ----

    def test_works_under_schedulezero_prefix_or_stripped(self):
        self.assertIn(b"<title>SZ</title>", self.req("GET", "/ScheduleZero/")[1])
        self.assertIn(b"<title>SZ</title>", self.req("GET", "/schedulezero/")[1])  # any case
        self.assertTrue(json.loads(self.req("GET", "/ScheduleZero/api/ping")[1])["ok"])
        self.assertTrue(json.loads(self.req("GET", "/api/ping")[1])["ok"])  # proxy stripped it
        conn = __import__("http.client").client.HTTPConnection("127.0.0.1", self.httpd.server_address[1])
        conn.request("GET", "/ScheduleZero")
        r = conn.getresponse()
        self.assertEqual((r.status, r.getheader("Location")), (301, "/ScheduleZero/"))
        conn.close()

    def test_cors_for_backup_server_use(self):
        st, _, h = self.req("OPTIONS", "/ScheduleZero/api/state")
        self.assertEqual(st, 204)
        self.assertEqual(h["Access-Control-Allow-Origin"], "*")
        self.assertIn("Authorization", h["Access-Control-Allow-Headers"])
        self.assertEqual(self.req("GET", "/api/ping")[2]["Access-Control-Allow-Origin"], "*")

    # ---- carpools & inbox ----

    def carpool(self, token, **body):
        st, raw, _ = self.req("POST", "/ScheduleZero/api/carpool", body, token)
        return st, json.loads(raw)

    def inbox(self, token):
        st, raw, _ = self.req("GET", "/api/state?since=-1&wait=0", token=token)
        return json.loads(raw)

    def test_carpool_request_answer_cancel_and_inbox(self):
        cat, ann, ben = self.token("cat"), self.token("ann"), self.token("ben")
        day = (date.today() + timedelta(days=2)).isoformat()
        self.req("POST", "/api/schedule", {"days": {day: {"type": "work", "start": 960, "end": 1440, "updated": 1}}}, cat)
        st, r = self.carpool(cat, action="create", kind="request", day=day, dir="to", to=["ann", "ben"], note="pls")
        self.assertEqual(st, 200)
        cid = r["carpool"]["id"]
        self.assertEqual(r["carpool"]["to"], ["ann", "ben"])
        # Both got a message; it names the start time.
        s_inbox = [m for m in self.inbox(ann)["inbox"] if m["carpool"] == cid]
        self.assertEqual(len(s_inbox), 1)
        self.assertEqual(s_inbox[0]["title"], "Cat asks for a ride to work")
        self.assertIn("starts 4:00 PM", s_inbox[0]["body"])
        self.assertEqual(s_inbox[0]["read"], 0)
        self.assertTrue(any(m["carpool"] == cid for m in self.inbox(ben)["inbox"]))
        self.assertFalse(any(m["carpool"] == cid for m in self.inbox(cat)["inbox"]))
        # Everyone sees the carpool itself.
        self.assertTrue(any(c["id"] == cid for c in self.inbox(ben)["carpools"]))

        # Only recipients can answer; answering notifies the sender.
        self.assertEqual(self.carpool(cat, action="respond", id=cid, answer="yes")[0], 400)
        st, r = self.carpool(ann, action="respond", id=cid, answer="yes")
        self.assertEqual(r["carpool"]["responses"]["ann"]["answer"], "yes")
        k_msgs = [m for m in self.inbox(cat)["inbox"] if m["carpool"] == cid]
        self.assertEqual(k_msgs[0]["title"], "Ann will drive you to work")

        # Mark as read: one message, then all.
        st, raw, _ = self.req("POST", "/api/inbox/read", {"ids": [s_inbox[0]["id"]]}, ann)
        self.assertEqual(json.loads(raw)["marked"], 1)
        self.assertTrue(all(m["read"] for m in self.inbox(ann)["inbox"] if m["carpool"] == cid))
        self.req("POST", "/api/inbox/read", {"all": True}, cat)
        self.assertTrue(all(m["read"] for m in self.inbox(cat)["inbox"]))

        # Only the sender can cancel; recipients get told.
        self.assertEqual(self.carpool(ann, action="cancel", id=cid)[0], 400)
        st, r = self.carpool(cat, action="cancel", id=cid)
        self.assertTrue(r["carpool"]["cancelled"])
        titles = [m["title"] for m in self.inbox(ben)["inbox"] if m["carpool"] == cid]
        self.assertIn("Cat cancelled the carpool to work", titles)
        self.assertEqual(self.carpool(ben, action="respond", id=cid, answer="yes")[0], 400)

    def test_carpool_validation(self):
        cat = self.token("cat")
        day = date.today().isoformat()
        for bad in [dict(kind="x", dir="to", to=["ann"]), dict(kind="offer", dir="up", to=["ann"]),
                    dict(kind="offer", dir="to", to=[]), dict(kind="offer", dir="to", to=["cat"])]:
            self.assertEqual(self.carpool(cat, action="create", day=day, **bad)[0], 400, bad)
        st, r = self.carpool(cat, action="create", kind="offer", day=day, dir="from", to=["ann"])
        self.assertEqual(st, 200)
        ann = self.token("ann")
        msg = [m for m in self.inbox(ann)["inbox"] if m["carpool"] == r["carpool"]["id"]][0]
        self.assertEqual(msg["title"], "Cat can drive you home from work")

    def test_new_message_is_pushed_with_mark_as_read(self):
        ann = self.token("ann")
        sub = {"endpoint": "https://push.example.invalid/ann", "keys": {}}
        st, raw, _ = self.req("POST", "/api/push/subscribe", {"deviceId": "dev-s", "subscription": sub}, ann)
        key = json.loads(raw)["key"]
        self.push.due(sz.now_ms())  # flush anything earlier
        cat = self.token("cat")
        st, r = self.carpool(cat, action="create", kind="offer", day=date.today().isoformat(), dir="to", to=["ann"])
        due = self.push.due(sz.now_ms())
        self.assertIn(("dev-s", sub["endpoint"]), due)
        st, raw, _ = self.req("GET", "/api/push/inbox?device=dev-s&key=" + key)
        n = json.loads(raw)["message"]
        self.assertTrue(n["message"])
        st, raw, _ = self.req("POST", "/api/push/read", {"deviceId": "dev-s", "key": key, "id": n["message"]})
        self.assertEqual(st, 200)
        self.assertTrue(all(m["read"] for m in self.inbox(ann)["inbox"] if m["id"] == n["message"]))
        # Carpool notifications switched off for that browser: no push.
        self.req("POST", "/api/push/schedule", {"deviceId": "dev-s", "items": [], "messages": False}, ann)
        self.carpool(cat, action="create", kind="offer", day=date.today().isoformat(), dir="from", to=["ann"])
        self.assertNotIn(("dev-s", sub["endpoint"]), self.push.due(sz.now_ms()))


class PeerMergeTests(unittest.TestCase):
    def test_servers_keep_the_most_recent_edit_whichever_side_has_it(self):
        a_dir, b_dir = tempfile.mkdtemp(), tempfile.mkdtemp()
        try:
            a, b = TStore(a_dir), TStore(b_dir)
            d1 = (date.today() + timedelta(days=1)).isoformat()
            d2 = (date.today() + timedelta(days=2)).isoformat()
            # Day 1: A has the newer edit. Day 2: B has the newer edit, and it's a deletion.
            a.merge_days("cat", {d1: {"type": "work", "start": 960, "end": 1440, "updated": 2000},
                                  d2: {"type": "off", "updated": 1000}})
            b.merge_days("cat", {d1: {"type": "off", "updated": 1000},
                                  d2: {"type": "none", "updated": 3000}})

            def sync(x, y):  # what peer_sync_loop does: pull, merge, push
                x.merge_all(y.snapshot()["people"])
                y.merge_all(x.snapshot()["people"])

            sync(a, b)
            for s in (a, b):
                self.assertEqual(s.people["cat"][d1]["start"], 960)
                self.assertEqual(s.people["cat"][d2]["type"], "none")
            # An older copy arriving later never overwrites; a newer one always does.
            b.merge_all({"cat": {d1: {"type": "off", "updated": 1500}}})
            self.assertEqual(b.people["cat"][d1]["type"], "work")
            b.merge_all({"cat": {d1: {"type": "off", "updated": 2500}}})
            sync(b, a)
            self.assertEqual(a.people["cat"][d1]["type"], "off")
        finally:
            shutil.rmtree(a_dir)
            shutil.rmtree(b_dir)

    def test_carpools_and_messages_merge_between_servers(self):
        a_dir, b_dir = tempfile.mkdtemp(), tempfile.mkdtemp()
        try:
            a, b = TStore(a_dir), TStore(b_dir)
            announced = []
            b.on_new_message = announced.append
            day = (date.today() + timedelta(days=1)).isoformat()
            rec = a.carpool_create("cat", "request", day, "from", ["ann", "ben"])
            snap = a.snapshot()
            b.merge_all(snap["people"], snap["carpools"], snap["messages"])
            self.assertIn(rec["id"], b.carpools)
            self.assertEqual(len(announced), 2)  # fresh messages get pushed on the other server too
            # Ann answers on A, Ben on B at the same time; both answers survive both ways.
            a.carpool_respond("ann", rec["id"], "yes")
            b.carpool_respond("ben", rec["id"], "no")
            sa, sb = a.snapshot(), b.snapshot()
            a.merge_all(sb["people"], sb["carpools"], sb["messages"])
            b.merge_all(sa["people"], sa["carpools"], sa["messages"])
            for s in (a, b):
                self.assertEqual({k: v["answer"] for k, v in s.carpools[rec["id"]]["responses"].items()},
                                 {"ann": "yes", "ben": "no"})
                self.assertEqual(len([m for m in s.messages.values() if m["to"] == "cat"]), 2)
            # Read on one server -> read on the other.
            a.mark_read("cat")
            sa = a.snapshot()
            b.merge_all(sa["people"], sa["carpools"], sa["messages"])
            self.assertTrue(all(m["read"] for m in b.messages.values() if m["to"] == "cat"))
            # Restart keeps it all.
            self.assertIn(rec["id"], TStore(b_dir).carpools)
        finally:
            shutil.rmtree(a_dir)
            shutil.rmtree(b_dir)

    def test_password_reset_from_setting_runs_once(self):
        d = tempfile.mkdtemp()
        try:
            s = TStore(d)
            s.set_password("cat", "abcd")
            sz.reset_passwords(s, "cat")
            self.assertFalse(s.has_password("cat"))
            s.set_password("cat", "efgh")
            sz.reset_passwords(s, "cat")  # same setting again (restart): nothing happens
            self.assertTrue(s.has_password("cat"))
            sz.reset_passwords(s, "cat #2")
            self.assertFalse(s.has_password("cat"))
        finally:
            shutil.rmtree(d)


class PrefsTests(unittest.TestCase):
    def test_theme_follows_the_account_and_newest_wins_between_servers(self):
        dirs = [tempfile.mkdtemp(), tempfile.mkdtemp()]
        try:
            a, b = TStore(dirs[0]), TStore(dirs[1])
            a.set_prefs("cat", {"theme": "forest", "updated": 100})
            self.assertEqual(a.snapshot("cat")["prefs"]["theme"], "forest")
            self.assertEqual(a.snapshot("ann")["prefs"], {})
            b.set_prefs("cat", {"theme": "ocean", "updated": 200})
            sa, sb = a.snapshot(), b.snapshot()
            a.merge_all(sb["people"], sb["carpools"], sb["messages"], sb["prefs"])
            b.merge_all(sa["people"], sa["carpools"], sa["messages"], sa["prefs"])
            for s in (a, b):
                self.assertEqual(s.prefs["cat"]["theme"], "ocean")
            a.set_prefs("cat", {"theme": "rose", "updated": 150})  # older than what's there
            self.assertEqual(a.prefs["cat"]["theme"], "ocean")
            a.set_prefs("cat", {"theme": "x;<bad>", "updated": 999})
            self.assertEqual(a.prefs["cat"]["theme"], "ocean")
            self.assertLessEqual(a.set_prefs("cat", {"theme": "mint", "updated": sz.now_ms() * 2})["updated"], sz.now_ms())
            self.assertEqual(TStore(dirs[0]).prefs["cat"]["theme"], "mint")  # saved
        finally:
            for d in dirs:
                shutil.rmtree(d)


class AccountSyncTests(unittest.TestCase):
    def setUp(self):
        self.dirs = [tempfile.mkdtemp(), tempfile.mkdtemp()]

    def tearDown(self):
        for d in self.dirs:
            shutil.rmtree(d)

    def test_data_from_before_accounts_becomes_accounts(self):
        d = self.dirs[0]
        day = date.today().isoformat()
        with open(os.path.join(d, "schedules.json"), "w") as f:
            json.dump({"rev": 3, "people": {"cat": {day: {"type": "off", "updated": 5}}, "ann": {}},
                       "carpools": {"c1": {"id": "c1", "from": "ann", "kind": "offer", "day": day, "dir": "to",
                                           "to": ["cat"], "created": 1,
                                           "responses": {"cat": {"answer": "yes", "at": 2}}}}}, f)
        s0 = sz.Store(d)
        self.assertEqual(s0.users["cat"]["name"], "Cat")
        s0.set_password("cat", "pass1")
        s = sz.Store(d)  # restart: same accounts, schedule, carpool and password
        self.assertEqual(s.people["cat"][day]["type"], "off")
        self.assertEqual(s.carpools["c1"]["responses"]["cat"]["answer"], "yes")
        self.assertTrue(s.has_password("cat"))
        self.assertTrue(sz.parse_color(s.users["cat"]["color"]))

    def test_password_most_recent_change_wins_and_tokens_are_shared(self):
        a, b = TStore(self.dirs[0]), TStore(self.dirs[1])
        t = a.set_password("cat", "first")
        b.merge_passwords(a.snapshot()["passwords"])
        self.assertEqual(b.person_for_token(t), "cat")  # one sign-in works on both servers
        t2 = b.login("cat", "first")
        self.assertTrue(t2)
        a.merge_passwords(b.snapshot()["passwords"])
        self.assertEqual(a.person_for_token(t2), "cat")
        # Reset on B, newer: A loses the password too; the old record can't come back.
        time.sleep(0.01)
        b.reset_password("cat")
        a.merge_passwords(b.snapshot()["passwords"])
        self.assertFalse(a.has_password("cat"))
        self.assertIsNone(a.person_for_token(t))
        b.merge_passwords({"cat": {"salt": "00", "hash": "x", "changed": 1, "tokens": []}})  # older
        self.assertFalse(b.has_password("cat"))
        # A new password set on A afterwards is newer: it wins everywhere.
        time.sleep(0.01)
        a.set_password("cat", "second")
        b.merge_passwords(a.snapshot()["passwords"])
        self.assertTrue(b.login("cat", "second"))
        self.assertIsNone(b.login("cat", "first"))


class TwoServersTests(unittest.TestCase):
    """Two real servers talking over HTTP like debian-server and the NAS: only one has SZ_PEERS,
    the other sits behind the /ScheduleZero prefix."""

    def test_everything_reaches_the_other_server(self):
        dirs = [tempfile.mkdtemp(), tempfile.mkdtemp()]
        servers = []
        try:
            sz.BASE_PATH = "/ScheduleZero"
            os.environ["SZ_PEER_KEY"] = "test-key"
            stores = [TStore(d) for d in dirs]
            for st in stores:
                h = sz.QuietServer(("127.0.0.1", 0), sz.make_handler(st, False, sz.PushStore(st.dir, st), None))
                threading.Thread(target=h.serve_forever, daemon=True).start()
                servers.append(h)
            nas = "http://127.0.0.1:%d/ScheduleZero" % servers[1].server_address[1]
            threading.Thread(target=sz.peer_sync_loop, args=(stores[0], [nas], "test-key", 0.2, False), daemon=True).start()

            def call(i, method, path, body=None, token=None):
                h = {"Content-Type": "application/json"}
                if token:
                    h["Authorization"] = "Bearer " + token
                base = "http://127.0.0.1:%d" % servers[i].server_address[1] + ("/ScheduleZero" if i else "")
                data = json.dumps(body).encode() if body is not None else None
                with urlopen(Request(base + path, data=data, method=method, headers=h), timeout=10) as r:
                    return json.loads(r.read())

            def eventually(check):
                for _ in range(50):
                    if check():
                        return True
                    time.sleep(0.1)
                return False

            # An account made on the NAS shows up on debian.
            new = call(1, "POST", "/api/users/create", {"name": "Newbie", "color": "#00FF00", "password": "pw9999"})
            self.assertTrue(eventually(lambda: new["id"] in stores[0].users))
            self.assertTrue(eventually(lambda: stores[0].person_for_token(new["token"]) == new["id"]))
            # Password set on debian works on the NAS, and so does the login token.
            tok = call(0, "POST", "/api/auth/setup", {"person": "cat", "password": "pw1234"})["token"]
            self.assertTrue(eventually(lambda: stores[1].person_for_token(tok) == "cat"))
            # Schedules both ways, newest wins.
            day = (date.today() + timedelta(days=1)).isoformat()
            call(0, "POST", "/api/schedule", {"days": {day: {"type": "off", "updated": sz.now_ms() - 5000}}}, tok)
            call(1, "POST", "/api/schedule", {"days": {day: {"type": "work", "start": 960, "end": 1440, "updated": sz.now_ms()}}}, tok)
            self.assertTrue(eventually(lambda: stores[0].people["cat"].get(day, {}).get("type") == "work"))
            # A carpool made on the NAS shows up on debian with its inbox message.
            s_tok = call(1, "POST", "/api/auth/setup", {"person": "ann", "password": "pw5678"})["token"]
            rec = call(1, "POST", "/api/carpool", {"action": "create", "kind": "offer", "day": day, "dir": "to", "to": ["cat"]}, s_tok)["carpool"]
            self.assertTrue(eventually(lambda: rec["id"] in stores[0].carpools))
            self.assertTrue(eventually(lambda: any(m["carpool"] == rec["id"] for m in stores[0].messages.values())))
            # Answered on debian -> the answer reaches the NAS.
            call(0, "POST", "/api/carpool", {"action": "respond", "id": rec["id"], "answer": "yes"}, tok)
            self.assertTrue(eventually(lambda: stores[1].carpools[rec["id"]]["responses"].get("cat", {}).get("answer") == "yes"))
        finally:
            for h in servers:
                h.shutdown()
            for d in dirs:
                shutil.rmtree(d)
            os.environ.pop("SZ_PEER_KEY", None)


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.dirs = [tempfile.mkdtemp(), tempfile.mkdtemp()]

    def tearDown(self):
        for d in self.dirs:
            shutil.rmtree(d)

    def test_colours(self):
        for good in ("#FF0000", "#00ffff", "#FFFFFF", "#80FF00", "#1a2bff"):
            self.assertTrue(sz.parse_color(good, main=True), good)
        for bad in ("#000000", "#FE0000", "#123456", "red", "#FFF", ""):
            self.assertIsNone(sz.parse_color(bad, main=True), bad)
        self.assertEqual(sz.parse_color("#000000"), "#000000")  # black is fine as an accent

    def test_create_edit_and_sync_accounts(self):
        a, b = sz.Store(self.dirs[0]), sz.Store(self.dirs[1])
        uid, token = a.create_user("  Sam  ", "#00ffff", "", "abcd")
        self.assertEqual(a.users[uid]["name"], "Sam")
        self.assertEqual(a.users[uid]["accent"], "#00FFFF")  # accent defaults to the colour
        self.assertEqual(a.person_for_token(token), uid)
        with self.assertRaises(ValueError):
            a.create_user("sam", "#FF0000", "", "abcd")  # name taken (any case)
        with self.assertRaises(ValueError):
            a.create_user("Dark", "#101010", "", "abcd")  # not bright
        with self.assertRaises(ValueError):
            a.create_user("Short", "#FF0000", "", "ab")
        a.update_user(uid, {"accent": "#000000", "name": "Sammy"})
        snap = a.snapshot()
        b.merge_all(snap["people"], snap["carpools"], snap["messages"], snap["prefs"], snap["users"])
        b.merge_passwords(snap["passwords"])
        self.assertEqual(b.users[uid]["name"], "Sammy")
        self.assertEqual(b.users[uid]["accent"], "#000000")
        self.assertEqual(b.person_for_token(token), uid)
        # A later edit on B wins back on A.
        time.sleep(0.01)
        b.update_user(uid, {"color": "#FF00FF"})
        sb = b.snapshot()
        a.merge_all(sb["people"], sb["carpools"], sb["messages"], sb["prefs"], sb["users"])
        self.assertEqual(a.users[uid]["color"], "#FF00FF")
        self.assertEqual([u["id"] for u in a.users_public()], [uid])
        self.assertTrue(a.users_public()[0]["hasPassword"])

    def test_deleting_the_password_file_is_a_reset_that_spreads(self):
        a, b = TStore(self.dirs[0]), TStore(self.dirs[1])
        a.set_password("cat", "first")
        b.merge_passwords(a.snapshot()["passwords"])
        os.remove(os.path.join(a.pw_dir, "cat.json"))  # by hand, on the server (even in the same millisecond)
        self.assertFalse(a.has_password("cat"))
        b.merge_passwords(a.snapshot()["passwords"])
        self.assertFalse(b.has_password("cat"))  # the other server didn't bring it back
        a.merge_passwords(b.snapshot()["passwords"])
        self.assertFalse(a.has_password("cat"))
        self.assertFalse([u for u in a.users_public() if u["id"] == "cat"][0]["hasPassword"])

    def test_carpool_limits(self):
        a = TStore(self.dirs[0])
        days = [(date.today() + timedelta(days=i)).isoformat() for i in range(1, 6)]
        a.carpool_create("cat", "request", days[0], "to", ["ann"])
        with self.assertRaises(ValueError):  # one per day and direction
            a.carpool_create("cat", "offer", days[0], "to", ["ben"])
        a.carpool_create("cat", "offer", days[0], "from", ["ben"])  # the other direction is fine
        c3 = a.carpool_create("cat", "request", days[1], "to", ["ann"])
        with self.assertRaises(ValueError):  # three open at most
            a.carpool_create("cat", "request", days[2], "to", ["ann"])
        a.carpool_cancel("cat", c3["id"])
        a.carpool_create("cat", "request", days[2], "to", ["ann"])  # room again
        a.carpool_create("ann", "request", days[3], "to", ["cat"])  # others have their own limit

    def test_prefs_carry_nicknames_rate_and_clock(self):
        a = TStore(self.dirs[0])
        a.set_prefs("cat", {"updated": 5, "theme": "midnight:purple:material", "nicknames": {"ann": " Sam  "},
                               "hourlyRate": "18.5", "taxRate": "12.25", "clockStyle": "ios", "scheduleName": "K. Smith"})
        p = a.snapshot("cat")["prefs"]
        self.assertEqual(p["taxRate"], 12.2)
        self.assertEqual(p["nicknames"], {"ann": "Sam"})
        self.assertEqual(p["hourlyRate"], 18.5)
        self.assertEqual(p["clockStyle"], "ios")
        self.assertEqual(p["scheduleName"], "K. Smith")
        a.set_prefs("cat", {"updated": 6, "clockStyle": "nonsense"})
        self.assertEqual(a.snapshot("cat")["prefs"]["clockStyle"], "android")
        self.assertIsNone(a.snapshot("cat")["prefs"]["taxRate"])

    def test_api_create_user_and_ping_lists_users_and_backups(self):
        st = sz.Store(self.dirs[0])
        h = sz.QuietServer(("127.0.0.1", 0), sz.make_handler(st, False, None, None))
        threading.Thread(target=h.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % h.server_address[1]
        try:
            def post(path, body, token=None):
                hd = {"Content-Type": "application/json"}
                if token:
                    hd["Authorization"] = "Bearer " + token
                try:
                    with urlopen(Request(base + path, data=json.dumps(body).encode(), method="POST", headers=hd)) as r:
                        return r.status, json.loads(r.read())
                except HTTPError as e:
                    return e.code, json.loads(e.read())
            st_, r = post("/api/users/create", {"name": "Ana", "color": "#ff8000", "accent": "#000000", "password": "pw12"})
            self.assertEqual(st_, 200)
            st_, r2 = post("/api/users/create", {"name": "ana", "color": "#ff8000", "password": "pw12"})
            self.assertEqual((st_, r2["error"]), (400, "Someone already has that name."))
            st_, r3 = post("/api/users/update", {"name": "Anna"}, r["token"])
            self.assertEqual(r3["user"]["name"], "Anna")
            with urlopen(base + "/api/users") as resp:
                users = json.loads(resp.read())["users"]
            self.assertEqual([(u["name"], u["accent"], u["hasPassword"]) for u in users], [("Anna", "#000000", True)])
            st.note_peer_url("https://other.example")
            with urlopen(base + "/api/ping") as resp:
                self.assertEqual(json.loads(resp.read())["backups"], ["https://other.example"])
        finally:
            h.shutdown()


class ScheduleReaderTests(unittest.TestCase):
    def words(self, rows):
        out = []
        for li, row in enumerate(rows):
            for text, x in row:
                out.append({"text": text, "x": x, "y": 100 + li * 40, "w": 30, "h": 20, "line": ("1", "1", str(li))})
        return out

    def test_finds_the_row_and_reads_each_day(self):
        rows = [
            [("Name", 10), ("11/30", 200), ("12/1", 300), ("12/2", 400), ("12/3", 500), ("12/4", 600), ("12/5", 700), ("12/6", 800)],
            [("Smith,", 10), ("Joe", 60), ("4p-12a", 200), ("OFF", 300), ("5-11", 400), ("4:00PM-12:30AM", 500)],
            [("Doe,", 10), ("Kay", 60), ("12p-8p", 200), ("off", 300), ("1600-2400", 400), ("OFF", 500), ("5p-1a", 600), ("off", 700), ("3pm-11pm", 800)],
        ]
        r = sz.parse_schedule_words(self.words(rows), "Kay Doe", date(2026, 11, 30))
        d = r["days"]
        self.assertEqual(d["2026-11-30"], {"type": "work", "start": 720, "end": 1200, "text": "12p-8p"})
        self.assertEqual(d["2026-12-01"]["type"], "off")
        self.assertEqual((d["2026-12-02"]["start"], d["2026-12-02"]["end"]), (960, 1440))
        self.assertEqual((d["2026-12-04"]["start"], d["2026-12-04"]["end"]), (1020, 1500))
        self.assertEqual((d["2026-12-06"]["start"], d["2026-12-06"]["end"]), (900, 1380))
        joe = sz.parse_schedule_words(self.words(rows), "Joe Smith", date(2026, 11, 30))["days"]
        self.assertEqual((joe["2026-12-03"]["start"], joe["2026-12-03"]["end"]), (960, 1470))
        self.assertIn("error", sz.parse_schedule_words(self.words(rows), "Nobody Here", date(2026, 11, 30)))

    def test_weekday_header_uses_the_week(self):
        rows = [[("Name", 10), ("Mon", 200), ("Tue", 300), ("Wed", 400)],
                [("Kay", 10), ("4p-12a", 200), ("off", 300), ("6p-2a", 400)]]
        d = sz.parse_schedule_words(self.words(rows), "kay", date(2026, 12, 2))["days"]
        self.assertEqual(sorted(d), ["2026-11-30", "2026-12-01", "2026-12-02"])
        self.assertEqual((d["2026-12-02"]["start"], d["2026-12-02"]["end"]), (1080, 1560))

    def test_grid_timesheet_without_readable_headers(self):
        # Like a printed weekly timesheet whose grey date header didn't survive OCR: the days come
        # from the columns of shift cells and the "Start Date" line. Names are made up.
        def cell(x, start, end, hrs):
            return [(start, x), ("-", x + 120), (end, x + 150), ("(%s)" % hrs, x + 300)]
        rows = [
            [("Start", 10), ("Date:", 80), ("Monday,", 160), ("November", 260), ("23,", 380), ("2026", 430)],
            [("Ann", 10), ("Example", 80)] + cell(400, "5:00PM", "10:00PM", "4.5") + cell(840, "5:00PM", "10:00PM", "5")
            + [("--", 1350)] + cell(2160, "4:30PM", "12:30AM", "7.5"),
            [("Ben", 10), ("Sample", 80)] + cell(400, "11:30AM", "5:00PM", "5") + cell(840, "14:30AM", "5:00PM", "5")
            + cell(1280, "11:00AM", "5:00PM", "5.5") + [("--", 1800), ("=", 2200)] + cell(2600, "11:00AM", "5:00PM", "5.5")
            + cell(3040, "11:30AM", "5:30PM", "5.5"),
            [("Cat", 10), ("Demo", 80), ("--", 500)] + cell(840, "3:00PM", "9:00PM", "6") + [("eee", 1400)],
        ]
        r = sz.parse_schedule_words(self.words(rows), "Ben Sampel", date(2026, 11, 30))
        d = r["days"]
        self.assertEqual(sorted(d)[0], "2026-11-23")
        self.assertEqual((d["2026-11-23"]["start"], d["2026-11-23"]["end"]), (690, 1020))  # 11:30 AM - 5 PM
        self.assertEqual(d["2026-11-24"]["start"], 690)  # "14:30AM" is a misread 11:30
        self.assertEqual(d["2026-11-26"]["type"], "off")
        self.assertEqual(d["2026-11-27"]["type"], "off")
        self.assertEqual((d["2026-11-29"]["start"], d["2026-11-29"]["end"]), (690, 1050))
        ann = sz.parse_schedule_words(self.words(rows), "Ann Example", date(2026, 11, 30))["days"]
        self.assertEqual((ann["2026-11-27"]["start"], ann["2026-11-27"]["end"]), (990, 1470))
        cat = sz.parse_schedule_words(self.words(rows), "cat demo", date(2026, 11, 30))["days"]
        self.assertEqual(cat["2026-11-23"]["type"], "off")
        self.assertEqual(cat["2026-11-25"]["type"], "off")  # specks read as letters

    def test_shift_text(self):
        self.assertEqual(sz._parse_shift("5-10"), (1020, 1320))
        self.assertEqual(sz._parse_shift("11-4"), (660, 960))
        self.assertEqual(sz._parse_shift("10:30-5"), (630, 1020))
        self.assertEqual(sz._parse_shift("6:00AM - 4:00PM (10)"), (360, 960))
        self.assertEqual(sz._parse_shift("5:00PM 12:30AM"), (1020, 1470))
        self.assertEqual(sz._parse_shift("11:00AM = 5:00PM (5.5)"), (660, 1020))
        self.assertEqual(sz._parse_shift("--"), "off")
        self.assertIsNone(sz._parse_shift("1:00AM-4:00AM"))


class ResetTests(unittest.TestCase):
    def test_first_account_owns_the_server_and_can_reset_everything(self):
        with tempfile.TemporaryDirectory() as d:
            st = sz.Store(d)
            owner, tok = st.create_user("Ann", "#FF0000", None, "pass1", "Wipe It")
            other, _ = st.create_user("Ben", "#00FFFF", None, "pass2", "ignored")
            pub = {u["id"]: u for u in st.users_public()}
            self.assertTrue(pub[owner].get("owner"))
            self.assertNotIn("owner", pub[other])
            self.assertEqual(st.reset_phrase(), "Wipe It")
            with self.assertRaises(PermissionError):
                st.reset_all(other, "Wipe It")
            with self.assertRaises(ValueError):
                st.reset_all(owner, "wipe it")  # case-sensitive
            st.merge_days(owner, {"2026-11-30": {"type": "work", "start": 960, "end": 1440, "updated": sz.now_ms()}})
            old_days = dict(st.people[owner])
            at = st.reset_all(owner, "Wipe It")
            self.assertEqual(st.users, {})
            self.assertIsNone(st.person_for_token(tok))
            # A peer or a phone that missed the reset can't bring old data back.
            st.merge_all({owner: old_days}, users={owner: {"name": "Ann", "color": "#FF0000", "accent": "#FF0000",
                                                         "created": at - 5, "updated": at - 5}})
            self.assertEqual(st.users, {})
            # Setup again: the next first account is the new owner, default phrase.
            again, _ = st.create_user("Cat", "#00FF00", None, "pass3")
            self.assertTrue(st.is_owner(again))
            self.assertEqual(st.reset_phrase(), sz.DEFAULT_RESET_PHRASE)

    def test_a_reset_on_one_server_reaches_the_other(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            one, two = sz.Store(a), sz.Store(b)
            owner, _ = one.create_user("Ann", "#FF0000", None, "pass1")
            snap = one.snapshot()
            two.merge_all(snap["people"], users=snap["users"], server=snap["server"], reset_at=snap["resetAt"])
            self.assertTrue(two.is_owner(owner))
            at = one.reset_all(owner, sz.DEFAULT_RESET_PHRASE)
            snap = one.snapshot()
            two.merge_all(snap["people"], users=snap["users"], server=snap["server"], reset_at=snap["resetAt"])
            self.assertEqual(two.users, {})
            self.assertEqual(two.reset_at, at)


class InboxAndDebtTests(unittest.TestCase):
    def setUp(self):
        self.dirs = [tempfile.mkdtemp() for _ in range(2)]

    def tearDown(self):
        for d in self.dirs:
            shutil.rmtree(d, ignore_errors=True)

    def test_dismissed_messages_leave_the_inbox_for_good(self):
        st = TStore(self.dirs[0])
        st.messages["m1"] = {"id": "m1", "to": "ann", "from": "ben", "kind": "x", "carpool": "", "title": "t",
                             "body": "b", "created": sz.now_ms(), "read": 1}
        self.assertEqual(len(st.snapshot("ann")["inbox"]), 1)
        st.dismiss_messages("ann", ["m1"])
        self.assertEqual(st.snapshot("ann")["inbox"], [])
        other = TStore(self.dirs[1])
        other.merge_all({}, messages=[st.messages["m1"]])
        self.assertEqual(other.snapshot("ann")["inbox"], [])

    def test_debts_are_shared_with_the_other_person(self):
        st = TStore(self.dirs[0])
        d = st.debt_save("ann", {"with": "ben", "dir": "owed", "amount": "12.5", "note": "gas"})
        self.assertEqual([x["id"] for x in st.snapshot("ben")["debts"]], [d["id"]])
        self.assertEqual(st.snapshot("cat")["debts"], [])
        paid = st.debt_save("ben", {"id": d["id"], "paid": sz.now_ms(), "amount": 999})
        self.assertTrue(paid["paid"])
        self.assertEqual(paid["amount"], 12.5)  # the other person can only mark it paid
        with self.assertRaises(PermissionError):
            st.debt_save("cat", {"id": d["id"], "paid": 0})
        mine = st.debt_save("cat", {"name": "Landlord", "dir": "owe", "amount": 300})
        self.assertEqual([x["id"] for x in st.snapshot("cat")["debts"]], [mine["id"]])
        with self.assertRaises(ValueError):
            st.debt_save("ann", {"with": "ben", "dir": "owe", "amount": 0})


if __name__ == "__main__":
    unittest.main(verbosity=2)
