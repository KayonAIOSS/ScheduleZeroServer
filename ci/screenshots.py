#!/usr/bin/env python3
"""End-to-end check + screenshots, run by CI.

Starts the real server with the built web app, seeds Samuel's and Autism's weeks through the API,
then drives the app like a person would: pick Kawaii's dot, sign in, look around, edit a day.
iPhone layout in WebKit (Safari's engine) and desktop layout in Chromium, dark and light.
Fails if the page throws an error. Usage: screenshots.py <dist-dir> <out-dir>
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

DIST, OUT = sys.argv[1], sys.argv[2]
PORT = 8799
BASE = f"http://127.0.0.1:{PORT}"
TZ = "America/Chicago"
os.makedirs(os.path.join(OUT, "logs"), exist_ok=True)


def api(method, path, body=None, token=None):
    headers = {"Content-Type": "application/json", "X-Device-Id": "ci-seed"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(urllib.request.Request(BASE + path, data=data, method=method, headers=headers), timeout=10) as r:
        return json.loads(r.read())


def seed(today: date):
    monday = today - timedelta(days=today.weekday())
    w = lambda s, e: {"type": "work", "start": s, "end": e, "updated": 1}
    off = {"type": "off", "updated": 1}
    weeks = {
        "samuel": {0: w(900, 1380), 2: w(1020, 1440), 4: off, "today": w(960, 1500)},
        "autism": {0: w(960, 1440), 3: w(1080, 1560), "today": w(840, 1320)},
        "kawaii": {0: w(960, 1440), 1: off, 2: w(1020, 1530), 3: w(960, 1440), 4: w(1080, 1560), 5: off, "today": w(960, 1470)},
    }
    for person, days in weeks.items():
        token = api("POST", "/api/auth/setup", {"person": person, "password": "ci-pass", "deviceId": "ci-seed"})["token"]
        payload = {}
        for k, v in days.items():
            d = today if k == "today" else monday + timedelta(days=k)
            payload[d.isoformat()] = v
        api("POST", "/api/schedule", {"days": payload}, token)


def main():
    data_dir = tempfile.mkdtemp()
    server = subprocess.Popen(
        [sys.executable, "server/schedulezero_server.py", "--port", str(PORT), "--data", data_dir, "--web", DIST, "--base", "/ScheduleZero"],
        stdout=open(os.path.join(OUT, "logs", "server.log"), "w"), stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(50):
            try:
                api("GET", "/api/ping")
                break
            except Exception:
                time.sleep(0.2)
        now = datetime.now(ZoneInfo(TZ)).replace(hour=14, minute=5, second=0, microsecond=0)
        seed(now.date())
        errors = []
        with sync_playwright() as p:
            iphone = p.devices.get("iPhone 15") or p.devices["iPhone 13"]
            runs = [
                ("iphone", p.webkit, dict(iphone)),
                ("desktop", p.chromium, {"viewport": {"width": 1440, "height": 900}}),
            ]
            for name, engine, opts in runs:
                browser = engine.launch()
                ctx = browser.new_context(timezone_id=TZ, locale="en-US", color_scheme="dark", **opts)
                page = ctx.new_page()
                page.clock.set_fixed_time(now)
                log = open(os.path.join(OUT, "logs", f"console-{name}.txt"), "w")
                page.on("console", lambda m, log=log: log.write(f"[{m.type}] {m.text}\n"))
                page.on("pageerror", lambda e, name=name: errors.append(f"{name}: {e}"))
                run_flow(page, name)
                log.close()
                browser.close()
        if errors:
            print("PAGE ERRORS:\n" + "\n".join(errors))
            sys.exit(1)
        print("screenshots ok")
    finally:
        server.terminate()


def shot(page, name):
    page.wait_for_timeout(450)
    page.screenshot(path=os.path.join(OUT, name + ".png"), full_page=False)
    print("saved", name)


def run_flow(page, n):
    page.goto(BASE + "/ScheduleZero/")
    page.wait_for_selector("[data-act=pick]", timeout=20000)
    shot(page, f"{n}-01-picker")
    page.click("[data-act=pick][data-arg=kawaii]")
    page.wait_for_selector("#pw", timeout=15000)
    shot(page, f"{n}-02-password")
    page.fill("#pw", "wrong-pass")
    page.click("[data-act=pw-submit]")
    page.wait_for_selector(".error", timeout=15000)
    page.fill("#pw", "ci-pass")
    page.click("[data-act=pw-submit]")
    page.wait_for_selector(".hero", timeout=15000)
    page.wait_for_timeout(1500)  # first sync round
    shot(page, f"{n}-03-home")
    if n == "iphone":
        page.evaluate("window.scrollBy(0, 700)")
        shot(page, f"{n}-04-home-scrolled")
        page.evaluate("window.scrollBy(0, -2000)")
    # Carpool: Samuel starts at the same time today, so the hero's car button is highlighted.
    page.click(".hero [data-act=carpool]")
    page.wait_for_selector(".cp-dir.match", timeout=5000)
    shot(page, f"{n}-04b-carpool-sheet")
    page.click("[data-act=cp-compose][data-arg='to:request']")
    page.fill("#cp-note", "ci " + n)
    shot(page, f"{n}-04c-carpool-compose")
    page.click("[data-act=cp-send]")
    page.wait_for_selector(".cp-card", timeout=10000)
    samuel = api("POST", "/api/auth/login", {"person": "samuel", "password": "ci-pass", "deviceId": "ci-samuel"})["token"]
    st = api("GET", "/api/state?since=-1&wait=0", token=samuel)
    mine = [m for m in st["inbox"] if m["title"] == "Kawaii asks for a ride to work" and ("ci " + n) in m["body"]]
    if not mine:
        raise SystemExit(f"{n}: Samuel never got the carpool request: {st['inbox']}")
    api("POST", "/ScheduleZero/api/carpool", {"action": "respond", "id": mine[0]["carpool"], "answer": "yes"}, samuel)
    page.wait_for_selector(".status.yes", timeout=40000)  # live update, no reload
    shot(page, f"{n}-04d-carpool-confirmed")
    page.keyboard.press("Escape")
    page.click("[data-act=side][data-arg=inbox]")
    page.wait_for_selector(".msg.unread", timeout=10000)
    shot(page, f"{n}-04e-inbox")
    page.click(".msg.unread [data-act=inbox-read]")
    page.wait_for_timeout(800)
    st = api("GET", "/api/state?since=-1&wait=0", token=api("POST", "/api/auth/login", {"person": "kawaii", "password": "ci-pass", "deviceId": "ci-k"})["token"])
    if any(m["read"] == 0 and m["title"] == "Samuel will drive you to work" for m in st["inbox"]):
        raise SystemExit(f"{n}: mark as read didn't reach the server")
    print(n, "carpool request, answer and mark-as-read all synced")
    page.click("[data-act=side][data-arg=home]")
    page.wait_for_selector(".hero", timeout=5000)
    page.click(".hero [data-act=compare]") if page.locator(".hero [data-act=compare]").count() else None
    shot(page, f"{n}-05-compare")
    page.keyboard.press("Escape")
    page.click("[data-act=side][data-arg^='week:']")
    page.wait_for_timeout(300)
    shot(page, f"{n}-06-week")
    if n == "iphone":
        page.click("[data-act=menu]")
        shot(page, f"{n}-07-week-menu")
        page.click(".menu-scrim")
    page.locator(".day-card, .tile-day").nth(1).click()
    page.wait_for_selector(".overlay", timeout=5000)
    shot(page, f"{n}-08-editor")
    page.click("[data-act=ed-mode][data-arg='0']")
    page.click("[data-act=ed-pick][data-arg=start]")
    shot(page, f"{n}-09-time-picker")
    page.click("[data-act=ed-slot][data-arg='1050']")
    page.click("[data-act=ed-save]")
    page.wait_for_timeout(800)
    shot(page, f"{n}-10-week-after-edit")
    page.click("[data-act=side][data-arg=home]")
    page.click("[data-act=side][data-arg=settings]")
    page.wait_for_timeout(300)
    shot(page, f"{n}-11-settings")
    if n == "iphone":
        page.evaluate("window.scrollBy(0, 900)")
        shot(page, f"{n}-12-settings-scrolled")
        page.evaluate("window.scrollBy(0, -3000)")
    page.click("[data-act=theme][data-arg=daylight]")
    page.wait_for_timeout(1200)
    tok = api("POST", "/api/auth/login", {"person": "kawaii", "password": "ci-pass", "deviceId": "ci-theme"})["token"]
    prefs = api("GET", "/api/state?since=-1&wait=0", token=tok).get("prefs", {})
    if prefs.get("theme") != "daylight":
        raise SystemExit(f"{n}: theme didn't reach the account: {prefs}")
    print(n, "theme saved to the account")
    shot(page, f"{n}-13-settings-light")
    page.click("[data-act=side][data-arg=home]")
    page.wait_for_timeout(300)
    shot(page, f"{n}-14-home-light")
    # The edit made above must have reached the server.
    state = api("POST", "/api/auth/login", {"person": "kawaii", "password": "ci-pass", "deviceId": "ci-check"})
    st = api("GET", "/api/state?since=-1&wait=0", token=state["token"])
    starts = [d.get("start") for d in st["people"]["kawaii"].values()]
    if 1050 not in starts:
        raise SystemExit(f"{n}: edited shift (start 1050) never reached the server: {starts}")
    print(n, "edit synced to server")


if __name__ == "__main__":
    main()
